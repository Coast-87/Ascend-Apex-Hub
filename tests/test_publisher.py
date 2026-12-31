import base64
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.governance.scope import Overlap, covers_scope, scope_overlap
from app.models import AuditEvent, Base, Membership, Space, Team
from app.publisher.importer import parse_skill_evolved
from app.publisher.models import PublicationOutbox
from app.publisher.render import canonical_json, content_digest, render_quickref
from app.publisher.schemas import (
    FamilyInput,
    ReleaseEntry,
    SearchContext,
    SearchRequest,
)
from app.publisher.search import MAX_SEARCH_PAGE_BYTES, rank_entries, scope_match
from app.publisher.service import (
    PublisherError,
    get_entry,
    get_file,
    get_head,
    get_release,
    invalidate_revision,
    list_families,
    list_invalidations,
    publish_entry,
    publish_family,
    publish_snapshot,
    rollback_snapshot,
)


def sample_entry(
    entry_id: UUID | None = None,
    revision: int = 1,
    *,
    enforcement="advice",
    soc="synthetic-device",
) -> ReleaseEntry:
    return ReleaseEntry(
        entry_id=entry_id or uuid4(),
        revision=revision,
        grade="L1",
        enforcement=enforcement,
        payload={
            "claim": {"subject": "synthetic.copy", "statement": "合成样本 <example>"},
            "scope": {"soc": soc, "total_bytes": {"min": 16, "min_inclusive": False}},
        },
    )


def sample_family(
    slug: str = "layout-demo", *, template: str = "# Synthetic layout template\n"
) -> FamilyInput:
    return FamilyInput(
        slug=slug,
        display_name="Synthetic Layout",
        keywords=["SyntheticCopy", "SyntheticSwitch"],
        examples=["Demo case"],
        template=template,
    )


class FamilyInputTests(unittest.TestCase):
    def test_template_path_can_only_be_generated_from_bounded_slug(self):
        for slug in (
            "../layout",
            "layout/..",
            "layout\\template",
            ".hidden",
            "A-layout",
            "layout--demo",
            "a" * 64,
        ):
            with self.subTest(slug=slug), self.assertRaises(ValidationError):
                sample_family(slug)
        with self.assertRaises(ValidationError):
            FamilyInput.model_validate(
                {**sample_family().model_dump(), "path": "../../template.md"}
            )
        with self.assertRaises(ValidationError):
            sample_family(template="样" * 22_000)


class ScopeSearchTests(unittest.TestCase):
    def test_blank_query_still_ranks_error_codes_and_applies_scope(self):
        normal = sample_entry(UUID(int=1))
        error = sample_entry(UUID(int=2))
        error.payload["error_codes"] = ["SYN123"]
        unrelated = sample_entry(UUID(int=3), soc="other-device")
        request = SearchRequest(
            release=1,
            query="   ",
            context=SearchContext(soc="synthetic-device", error_codes=["syn123"]),
        )
        with patch("app.publisher.search._extract_document") as extract:
            result = rank_entries([normal, error, unrelated], request)
        extract.assert_not_called()
        self.assertEqual([hit.entry for hit in result.items], [error, normal])

    def test_deterministic_pagination_never_calls_external_embeddings(self):
        entries = [sample_entry(UUID(int=i)) for i in range(1, 27)]
        request = SearchRequest(release=1, query="合成", limit=2)
        with (
            patch.dict("os.environ", APEX_EMBEDDING_URL="https://unused.invalid"),
            patch("httpx.post") as post,
        ):
            result = rank_entries(reversed(entries), request)
        post.assert_not_called()
        self.assertEqual([hit.entry for hit in result.items], entries[:2])
        self.assertEqual(result.next_cursor, 2)

    def test_proven_mismatch_wins_over_unknown(self):
        entry = sample_entry()
        self.assertEqual(scope_match(entry, SearchContext(total_bytes=16)), "NO_MATCH")
        self.assertEqual(scope_match(entry, SearchContext(total_bytes=17)), "UNKNOWN")
        self.assertEqual(
            scope_match(entry, SearchContext(soc="SYNTHETIC-DEVICE", total_bytes=17)),
            "MATCH",
        )

    def test_search_ranks_matches_before_unknown_and_pages_results(self):
        exact = sample_entry()
        unknown = sample_entry(enforcement="hard_ban", soc=None)
        unrelated = sample_entry(soc="other-device")
        request = SearchRequest(
            release=1,
            query="合成样本",
            context=SearchContext(soc="synthetic-device", total_bytes=17),
            limit=1,
        )
        entries = [unknown, unrelated, exact]
        first = rank_entries(entries, request)
        self.assertEqual(first.items[0].entry.entry_id, exact.entry_id)
        self.assertEqual(first.next_cursor, 1)
        second = rank_entries(
            entries, request.model_copy(update={"cursor": first.next_cursor})
        )
        self.assertEqual(second.items[0].scope_match, "UNKNOWN")
        self.assertEqual(second.items[0].entry.entry_id, unknown.entry_id)
        self.assertIsNone(second.next_cursor)

    def test_search_limits_response_bytes_and_preserves_skipped_offset(self):
        entries = [
            sample_entry().model_copy(update={"payload": {"boundary": "x" * 50_000}})
            for _ in range(12)
        ]
        request = SearchRequest(release=1)
        first = rank_entries(entries, request)
        self.assertLess(
            len(first.model_dump_json().encode("utf-8")), MAX_SEARCH_PAGE_BYTES
        )
        self.assertEqual(first.next_cursor, len(first.items))
        second = rank_entries(
            entries, request.model_copy(update={"cursor": first.next_cursor})
        )
        self.assertFalse(
            {hit.entry.entry_id for hit in first.items}
            & {hit.entry.entry_id for hit in second.items}
        )

    def test_hybrid_search_supports_ascend_synonyms_and_bilingual_terms(self):
        ub_entry = sample_entry().model_copy(
            update={
                "payload": {
                    "claim": {
                        "subject": "FlashAttention.unified_buffer",
                        "statement": "Enable double_buffer for float16 tiling on Ascend910B",
                    },
                    "scope": {"soc": "Ascend910B", "dtype": "float16"},
                }
            }
        )
        other_entry = sample_entry().model_copy(
            update={
                "payload": {
                    "claim": {
                        "subject": "Softmax.norm",
                        "statement": "Reduce vector instruction stalls",
                    },
                    "scope": {"soc": "Ascend910B"},
                }
            }
        )
        # Query using Chinese + Ascend abbreviations ("ub 双缓冲 fp16 fa")
        result = rank_entries(
            [other_entry, ub_entry],
            SearchRequest(release=1, query="ub 双缓冲 fp16 fa"),
        )
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].entry.entry_id, ub_entry.entry_id)

    def test_params_interval_scope_matching_and_overlap(self):
        entry = sample_entry().model_copy(
            update={
                "payload": {
                    "legacy_id": "SYN-001",
                    "claim": {
                        "subject": "synthetic.sparse",
                        "statement": "Use sparse read when C >= 2048",
                    },
                    "scope": {
                        "soc": "910b",
                        "params": {"C": {"min": 2048, "min_inclusive": True}},
                    },
                }
            }
        )
        self.assertEqual(
            scope_match(entry, SearchContext(soc="910b", params={"C": 1024})),
            "NO_MATCH",
        )
        self.assertEqual(
            scope_match(entry, SearchContext(soc="910b", params={"C": 2048})),
            "MATCH",
        )
        self.assertEqual(
            scope_match(entry, SearchContext(soc="910b")),
            "UNKNOWN",
        )
        with self.assertRaises(ValidationError):
            SearchContext(soc="910b", params={"flag": True})

        low = {"soc": "910b", "params": {"W_out": {"max": 64, "max_inclusive": True}}}
        high = {"soc": "910b", "params": {"W_out": {"min": 65, "min_inclusive": True}}}
        mid = {
            "soc": "910b",
            "params": {"W_out": {"min": 32, "max": 96, "min_inclusive": True}},
        }
        self.assertEqual(scope_overlap(low, high), Overlap.DISJOINT)
        self.assertEqual(scope_overlap(low, mid), Overlap.OVERLAP)
        self.assertTrue(
            covers_scope(
                low,
                {
                    "soc": "910b",
                    "params": {"W_out": {"max": 32, "max_inclusive": True}},
                },
            )
        )

    def test_quickref_renderer_and_skill_importer_parser(self):
        from clients.skill_bridge.protocol import release_file_path

        self.assertEqual(
            release_file_path("quickref"), "knowledge-base/evolved/QUICKREF.md"
        )
        e_adv = sample_entry(enforcement="advice")
        e_ban = sample_entry(enforcement="hard_ban")
        qr = render_quickref([e_adv, e_ban], release_seq=2)
        self.assertEqual(qr.file_id, "quickref")
        text = qr.content.decode("utf-8")
        self.assertIn("&lt;example&gt;", text)
        self.assertLess(text.index("hard_ban"), text.index("advice"))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            evolved = root / "knowledge-base" / "evolved"
            fams = evolved / "families"
            tpls = root / "resources" / "op-kb-templates"
            fams.mkdir(parents=True)
            tpls.mkdir(parents=True)
            (evolved / "INDEX.json").write_text(
                json.dumps(
                    {
                        "core_files": {"overrides": "overrides.md"},
                        "families": {
                            "synthetic-fam": {
                                "display_name": "Synthetic Family",
                                "file": "families/synthetic-fam.md",
                                "ext_template": "ext-synthetic-fam.md",
                                "keywords": ["synthetic"],
                                "examples": ["SynOp"],
                            }
                        },
                        "error_code_routes": {"507035": ["overrides.md#OVR-001"]},
                    }
                ),
                encoding="utf-8",
            )
            (evolved / "overrides.md").write_text(
                "### [OVR-001] Synthetic Rule (`[L2]` | source)\n- **Action**: test\n",
                encoding="utf-8",
            )
            (fams / "synthetic-fam.md").write_text(
                "### [PAT-SYN-001] Synthetic Pattern (`[L1]` | source)\n- **Mode**: fast\n",
                encoding="utf-8",
            )
            (tpls / "ext-synthetic-fam.md").write_text("# Syn\n", encoding="utf-8")
            entries, families = parse_skill_evolved(root)
            self.assertEqual(len(entries), 2)
            self.assertEqual(len(families), 1)
            ovr = next(e for e in entries if e.payload["legacy_id"] == "OVR-001")
            self.assertEqual(ovr.grade, "L2")
            self.assertEqual(ovr.enforcement, "protected_rule")
            self.assertEqual(ovr.payload["error_codes"], ["507035"])


@unittest.skipUnless(
    os.getenv("APEX_PUBLISHER_TEST_DB"), "real PostgreSQL URL required"
)
class PostgreSQLPublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ["APEX_PUBLISHER_TEST_DB"]
        schema = f"publisher_test_{uuid4().hex}"
        admin_engine = create_engine(url)
        cls.addClassCleanup(admin_engine.dispose)

        def drop_schema():
            with admin_engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True, if_exists=True))

        with admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        cls.addClassCleanup(drop_schema)
        cls.engine = create_engine(
            url, connect_args={"options": f"-csearch_path={schema}"}
        )
        cls.addClassCleanup(cls.engine.dispose)
        Base.metadata.create_all(cls.engine)

    def create_space(self) -> UUID:
        identifier = uuid4()
        with Session(self.engine) as session, session.begin():
            session.add(Space(id=identifier, slug=f"synthetic-{identifier.hex}"))
        return identifier

    def create_member(self, space_id: UUID, *, role: str) -> UUID:
        team_id = uuid4()
        with Session(self.engine) as session, session.begin():
            session.add(Team(id=team_id, slug=f"synthetic-{team_id.hex}"))
            session.flush()
            session.add(Membership(space_id=space_id, team_id=team_id, role=role))
        return team_id

    def test_release_file_hash_and_space_isolation(self):
        space_id = self.create_space()
        other_space = self.create_space()
        entry = sample_entry()
        with Session(self.engine) as session, session.begin():
            manifest = publish_entry(session, space_id, expected_head=0, entry=entry)
        with Session(self.engine) as session:
            latest = get_release(session, space_id)
            body = latest.model_dump(
                mode="json", exclude={"manifest_hash", "signature"}, exclude_unset=True
            )
            self.assertEqual(latest.manifest_hash, content_digest(canonical_json(body)))
            self.assertEqual(latest, manifest)
            for expected_file in latest.files:
                file = get_file(
                    session, space_id, release_seq=1, file_id=expected_file.id
                )
                self.assertEqual(content_digest(file.content), expected_file.sha256)
                self.assertEqual(len(file.content), expected_file.size)
                if file.file_id != "index":
                    self.assertIn(b"&lt;example&gt;", file.content)
            with self.assertRaises(PublisherError) as denied:
                get_entry(session, other_space, entry.entry_id, release_seq=1)
            self.assertEqual(denied.exception.status_code, 404)

    def test_shared_files_omit_legacy_problem_but_preserve_history_and_protected_scope(
        self,
    ):
        space = self.create_space()
        legacy = sample_entry()
        legacy.payload["scope"] = {"operator": "synthetic-05"}
        legacy.payload["claim"]["statement"] = "first batch observation"
        rule = sample_entry(enforcement="hard_ban")
        rule.payload["scope"] = {"operator": "synthetic-05"}
        with Session(self.engine) as session, session.begin():
            publish_snapshot(
                session,
                space,
                expected_head=0,
                entries=[legacy, rule],
                allow_protected_seed=True,
            )
            general = sample_entry()
            manifest = publish_entry(session, space, expected_head=1, entry=general)
            self.assertEqual(manifest.offline_scope, "general")
            self.assertEqual(
                get_entry(session, space, legacy.entry_id, release_seq=2), legacy
            )
            self.assertEqual(len(manifest.entries), 3)
            self.assertEqual(
                {x.id for x in manifest.files},
                {"index", "quickref", str(general.entry_id), str(rule.entry_id)},
            )
            for file in manifest.files:
                raw = get_file(session, space, release_seq=2, file_id=file.id).content
                self.assertNotIn(str(legacy.entry_id).encode(), raw)
                self.assertNotIn(b"first batch observation", raw)
            with self.assertRaises(PublisherError):
                get_file(session, space, release_seq=2, file_id=str(legacy.entry_id))

    def test_configured_signer_uses_canonical_unsigned_manifest(self):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
        )

        space_id = self.create_space()
        key = Ed25519PrivateKey.generate()
        with TemporaryDirectory() as destination:
            private_key = Path(destination) / "test-private-key.pem"
            private_key.write_bytes(
                key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
            )
            env = {
                "APEX_SNAPSHOT_SIGNING_KEY": str(private_key),
                "APEX_SNAPSHOT_SIGNING_KEY_ID": "synthetic-test",
            }
            with (
                patch.dict(os.environ, env),
                Session(self.engine) as session,
                session.begin(),
            ):
                manifest = publish_entry(
                    session, space_id, expected_head=0, entry=sample_entry()
                )
        body = manifest.model_dump(
            mode="json", exclude={"manifest_hash", "signature"}, exclude_unset=True
        )
        self.assertEqual(manifest.signature.key_id, "synthetic-test")
        signature = base64.b64decode(manifest.signature.value, validate=True)
        key.public_key().verify(signature, canonical_json(body))
        with self.assertRaises(InvalidSignature):
            key.public_key().verify(
                signature, canonical_json({**body, "release_seq": 2})
            )

    def test_rollback_cannot_restore_invalidated_revision(self):
        space_id = self.create_space()
        first = sample_entry()
        next_entry = sample_entry(first.entry_id, 2)
        with Session(self.engine) as session, session.begin():
            publish_entry(session, space_id, expected_head=0, entry=first)
            publish_entry(session, space_id, expected_head=1, entry=next_entry)
        with Session(self.engine) as session, session.begin():
            event = invalidate_revision(
                session,
                space_id,
                expected_head=2,
                entry_id=first.entry_id,
                revision=1,
                reason="Synthetic invalidation",
            )
            self.assertEqual(event.epoch, 1)
        with Session(self.engine) as session:
            with self.assertRaises(PublisherError) as stale:
                publish_entry(
                    session,
                    space_id,
                    expected_head=2,
                    expected_epoch=0,
                    entry=next_entry,
                )
            self.assertEqual(stale.exception.code, "STALE_DECISION")
            with self.assertRaises(PublisherError):
                get_file(session, space_id, release_seq=1, file_id=str(first.entry_id))
            with self.assertRaises(PublisherError):
                get_entry(session, space_id, first.entry_id, release_seq=1)
            self.assertEqual(list_invalidations(session, space_id).items[0].epoch, 1)
            self.assertEqual(
                get_entry(session, space_id, first.entry_id, release_seq=2).revision, 2
            )
        with Session(self.engine) as session, session.begin():
            release = rollback_snapshot(
                session, space_id, expected_head=2, target_seq=1
            )
            self.assertEqual(release.release_seq, 3)
            self.assertEqual(release.entries, [])
            self.assertEqual(release.invalidation_epoch, 1)

    def test_family_template_follows_pinned_release_and_does_not_reclassify_entries(
        self,
    ):
        space_id = self.create_space()
        other_space = self.create_space()
        reviewer_team = self.create_member(space_id, role="maintainer")
        knowledge = sample_entry()
        original_family = sample_family()
        family_id = f"family-{original_family.slug}"
        updated_family = sample_family(template="# Revised synthetic template\n")
        with Session(self.engine) as session, session.begin():
            legacy_release = publish_entry(
                session, space_id, expected_head=0, entry=knowledge
            )
            first = publish_family(
                session,
                space_id,
                expected_head=1,
                reviewer_team_id=reviewer_team,
                reason="Approve synthetic layout family",
                family=original_family,
            )
            self.assertEqual(first.families[0].revision, 1)
            self.assertEqual(first.entries, legacy_release.entries)
            self.assertNotIn("families", legacy_release.model_dump(exclude_unset=True))

            second = publish_entry(
                session, space_id, expected_head=2, entry=sample_entry()
            )
            self.assertEqual(second.families, first.families)
            third = publish_family(
                session,
                space_id,
                expected_head=3,
                reviewer_team_id=reviewer_team,
                reason="Approve revised synthetic template",
                family=updated_family,
            )
            self.assertEqual(third.families[0].revision, 2)
            self.assertEqual(third.entries, second.entries)

            reverted = rollback_snapshot(
                session, space_id, expected_head=4, target_seq=2
            )
            self.assertEqual(reverted.families, first.families)

        with Session(self.engine) as session:
            self.assertEqual(list_families(session, space_id, release_seq=1).items, [])
            self.assertEqual(
                list_families(session, space_id, release_seq=5).items, first.families
            )
            self.assertEqual(
                get_file(session, space_id, release_seq=4, file_id=family_id).content,
                updated_family.template.encode(),
            )
            reverted_file = get_file(
                session, space_id, release_seq=5, file_id=family_id
            )
            self.assertEqual(
                reverted_file.path, "resources/op-kb-templates/ext-layout-demo.md"
            )
            self.assertEqual(reverted_file.content, original_family.template.encode())
            record = next(record for record in reverted.files if record.id == family_id)
            self.assertEqual(reverted_file.sha256, record.sha256)
            index = json.loads(
                get_file(session, space_id, release_seq=5, file_id="index").content
            )
            self.assertEqual(
                index["families"]["layout-demo"]["ext_template"], "ext-layout-demo.md"
            )
            self.assertEqual(
                get_entry(session, space_id, knowledge.entry_id, release_seq=5),
                knowledge,
            )
            events = session.scalars(
                select(AuditEvent).where(
                    AuditEvent.space_id == space_id,
                    AuditEvent.action == "family.published",
                )
            ).all()
            self.assertCountEqual(
                [event.details["revision"] for event in events], [1, 2]
            )
            with self.assertRaises(PublisherError):
                get_file(session, other_space, release_seq=5, file_id=family_id)

    def test_family_registration_requires_maintainer_and_rejects_overlapping_keywords(
        self,
    ):
        contributor_space = self.create_space()
        contributor = self.create_member(contributor_space, role="contributor")
        space_id = self.create_space()
        reviewer = self.create_member(space_id, role="maintainer")
        template = sample_family()
        with Session(self.engine) as session:
            with self.assertRaises(PublisherError) as forbidden:
                publish_family(
                    session,
                    contributor_space,
                    expected_head=0,
                    reviewer_team_id=contributor,
                    reason="Synthetic review",
                    family=template,
                )
            self.assertEqual(forbidden.exception.code, "FORBIDDEN")
        with Session(self.engine) as session, session.begin():
            first = publish_family(
                session,
                space_id,
                expected_head=0,
                reviewer_team_id=reviewer,
                reason="Synthetic review",
                family=template,
            )
            repeated = publish_family(
                session,
                space_id,
                expected_head=1,
                reviewer_team_id=reviewer,
                reason="Repeated synthetic review",
                family=template,
            )
            self.assertEqual(first, repeated)
        with Session(self.engine) as session:
            alias = FamilyInput.model_validate(
                {
                    **template.model_dump(),
                    "slug": "another-family",
                    "keywords": ["syntheticcopy"],
                }
            )
            with self.assertRaises(PublisherError) as conflict:
                publish_family(
                    session,
                    space_id,
                    expected_head=1,
                    reviewer_team_id=reviewer,
                    reason="Synthetic review",
                    family=alias,
                )
            self.assertEqual(conflict.exception.code, "FAMILY_KEYWORD_CONFLICT")
            self.assertEqual(get_head(session, space_id).head_seq, 1)

    def test_protected_seed_cannot_be_removed_revised_or_invalidated(self):
        space_id = self.create_space()
        protected = sample_entry(enforcement="hard_ban")
        with Session(self.engine) as session, session.begin():
            publish_snapshot(
                session,
                space_id,
                expected_head=0,
                entries=[protected],
                allow_protected_seed=True,
            )
        with Session(self.engine) as session:
            with self.assertRaises(PublisherError) as missing:
                publish_snapshot(session, space_id, expected_head=1, entries=[])
            self.assertEqual(missing.exception.code, "PROTECTED_RULE")
            with self.assertRaises(PublisherError) as revised:
                publish_entry(
                    session,
                    space_id,
                    expected_head=1,
                    entry=sample_entry(protected.entry_id, 2),
                )
            self.assertEqual(revised.exception.code, "PROTECTED_RULE")
            with self.assertRaises(PublisherError) as invalidated:
                invalidate_revision(
                    session,
                    space_id,
                    expected_head=1,
                    entry_id=protected.entry_id,
                    revision=1,
                    reason="Synthetic invalidation",
                )
            self.assertEqual(invalidated.exception.code, "PROTECTED_RULE")

    def test_uncommitted_publication_does_not_advance_head(self):
        space_id = self.create_space()
        with Session(self.engine) as writer:
            publish_entry(writer, space_id, expected_head=0, entry=sample_entry())
            with Session(self.engine) as reader:
                self.assertEqual(get_head(reader, space_id).head_seq, 0)
            writer.rollback()
        with Session(self.engine) as reader:
            self.assertEqual(get_head(reader, space_id).head_seq, 0)
            self.assertEqual(
                reader.scalar(
                    select(func.count())
                    .select_from(PublicationOutbox)
                    .where(PublicationOutbox.space_id == space_id)
                ),
                0,
            )

    def test_two_publishers_only_accept_one_decision_against_same_head(self):
        space_id = self.create_space()
        barrier = Barrier(2, timeout=10)

        def attempt() -> str:
            try:
                with Session(self.engine) as session, session.begin():
                    barrier.wait()
                    publish_entry(
                        session, space_id, expected_head=0, entry=sample_entry()
                    )
                return "published"
            except PublisherError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(attempt) for _ in range(2)]
            self.assertCountEqual(
                [call.result(timeout=20) for call in attempts],
                ["published", "STALE_DECISION"],
            )
        with Session(self.engine) as session:
            self.assertEqual(get_head(session, space_id).head_seq, 1)
