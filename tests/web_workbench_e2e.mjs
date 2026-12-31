// Only run on the disposable loopback Hub with the synthetic fixtures from tests/workbench.py.
// Set APEX_SYNTHETIC_ORIGIN and APEX_SYNTHETIC_LOGIN (path to a local username/password JSON file).
// This writes synthetic announcements, handoffs, knowledge and probe records. It never calls Judge.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import test from 'node:test';

const env = process.env;
if (env.APEX_SYNTHETIC_ORIGIN || env.APEX_SYNTHETIC_LOGIN) {
  test('synthetic local workspace supports the full five-page manual flow', async () => {
    const url = new URL(env.APEX_SYNTHETIC_ORIGIN);
    assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname));
    assert.ok(['http:', 'https:'].includes(url.protocol));
    assert.ok(url.port && !url.username && !url.password);
    const creds = JSON.parse(await readFile(env.APEX_SYNTHETIC_LOGIN, 'utf8'));
    const { chromium } = createRequire(import.meta.url)(env.APEX_PLAYWRIGHT_MODULE || 'playwright');
    const browser = await chromium.launch({ channel: env.APEX_BROWSER_CHANNEL || undefined });
    try {
      const context = await browser.newContext({ viewport: { width: 1340, height: 940 } });
      const page = await context.newPage();
      await context.route('**/*', (route) =>
        new URL(route.request().url()).origin === url.origin ? route.continue() : route.abort(),
      );
      const failures = [];
      const boardWrites = [];
      page.on('request', (req) => {
        const path = new URL(req.url()).pathname;
        if (path === '/api/v1/dashboard/board' && req.method() === 'PUT')
          boardWrites.push(req.postDataJSON());
        if (!/^\/api\/v1\/(dashboard|ledger|facts|skills|tools|submissions)\b/.test(path)) return;
        const headers = req.headers();
        if (!headers['x-apex-batch'] || !headers['x-apex-round'] || !headers['x-apex-revision'])
          failures.push(['missing batch context', path]);
      });
      const stamp = String(Date.now());
      const test = '联调 ' + stamp;
      const slug = env.APEX_SYNTHETIC_OP || '05-multilabelmarginloss';
      page.on('pageerror', (e) => failures.push(e.message));
      page.on('response', (r) => {
        if (r.status() >= 400) failures.push([r.status(), new URL(r.url()).pathname]);
      });
      page.on('console', (msg) => {
        if (msg.type() === 'error') failures.push(msg.type());
      });
      page.setDefaultTimeout(8000);
      const click = (text) => page.getByRole('button', { name: text, exact: true }).first().click();
      const nav = (name) => page.locator('#nav-' + name).click();
      const fill = (name, v) => page.locator('#edit-form [name="' + name + '"]').fill(v);
      const save = async (endpoint) => {
        const [response] = await Promise.all([
          page.waitForResponse((r) => r.url().includes(endpoint) && r.request().method() !== 'GET'),
          page.locator('#edit-submit').click(),
        ]);
        assert.ok(response.ok(), endpoint);
        await page.locator('#modal-edit').waitFor({ state: 'hidden' });
      };
      const login = async ({ username, password }) => {
        await page.locator('#login-username').fill(username);
        await page.locator('#login-password').fill(password);
        await page.locator('#login-submit').click();
        await page.locator('#aw-count').waitFor();
      };
      const logout = async () => {
        await page.locator('#btn-open-profile').click();
        await click('退出账号');
        await page.locator('#login-username').waitFor();
      };
      await page.goto(url.origin + '/login');
      await login(creds);
      assert.equal((await page.locator('#aw-team').textContent()).trim(), 'synthetic');
      assert.equal(await page.locator('nav [role=tab]').count(), 5);
      await click('赛况速览');
      await page.keyboard.press('Escape');
      await nav('home');
      await click('编辑公告');
      await fill('text', test + ' 请在提测前检查黄金基线。');
      await save('/dashboard/announcement');
      await page.locator('#announcement').filter({ hasText: stamp }).waitFor();
      await page.locator('.op-name').filter({ hasText: slug }).click();
      await click('编辑备注');
      await fill('text', test + ' 请核对小尺寸输入。');
      await save('/note');
      await page.locator('#dr-body').getByText(test, { exact: false }).waitFor();
      const claim = page.getByRole('button', { name: '领取写锁' });
      await claim.click();
      await Promise.all([
        page.waitForResponse(
          (r) => r.url().includes('/ledger/ops/' + slug + '?') && r.request().method() === 'GET',
        ),
        click('续期'),
      ]);
      await page.getByRole('button', { name: '主号提测' }).waitFor();
      await click('主号提测');
      await page.locator('#edit-title').getByText('主号提测').waitFor();
      assert.match(await page.locator('#edit-body').textContent(), /该通道尚未授权/);
      await page.keyboard.press('Escape');
      await click('释放并交接');
      await fill('handoff', '版本 r0\n请先完善测试用例\n风险为场景缺失 ' + stamp);
      await save('/release');
      await claim.waitFor();
      await click('查重与溯源');
      await page.locator('#dr-body').getByText('写锁交接', { exact: true }).last().waitFor();
      await page.keyboard.press('Escape');
      await nav('kb');
      const localTitle = '第一批边界条件 ' + stamp;
      for (const [title, applicability] of [
        [test, 'general'],
        [localTitle, 'batch'],
      ]) {
        await click('提交知识');
        await page.locator('#edit-form [name="applicability"]').selectOption(applicability);
        if (applicability === 'batch')
          await page.locator('#edit-form [name="op_slug"]').selectOption(slug);
        for (const [name, value] of Object.entries({
          title,
          content: '在小输入集合上复测',
          conditions: '910B',
          counterexample: '对齐边界不同',
          evidence: '模拟输入的四组结果',
        }))
          await fill(name, value);
        await save('/facts/knowledge');
        await page.locator('select[aria-label="审核状态"]').selectOption('pending');
        await page.locator('summary').filter({ hasText: title }).click();
        await click('审核发布');
        await save('/review');
        await page.locator('select[aria-label="审核状态"]').selectOption('published');
        await page.locator('summary').filter({ hasText: title }).waitFor();
      }
      await click('探针事实');
      await click('预约探针');
      await page.locator('#edit-form [name="op_slug"]').selectOption(slug);
      await fill('hypothesis', test + ' 小尺寸占比');
      await save('/facts/probes');
      const item = page.locator('.probe').filter({ hasText: stamp });
      await item.getByRole('button', { name: '回填结果' }).click();
      for (const [name, value] of Object.entries({
        delta_est_hid: '0.03',
        delta_wall: '-2',
        vis_times: '0.11, 0.23, 0.35',
        buckets: '{"小":3,"中":6,"大":1}',
        conclusion: '中尺寸占比最高',
      }))
        await fill(name, value);
      await save('/result');
      await item.locator('progress').first().waitFor();
      await click('技能包');
      for (const label of ['下载主线技能包', '下载探针技能包']) {
        const [download] = await Promise.all([
          page.waitForEvent('download'),
          page.getByText(label, { exact: true }).click(),
        ]);
        assert.equal(await download.failure(), null);
      }
      await nav('compute');
      await page.getByText('全队提测流水').waitFor();
      await page.locator('select[aria-label="轨道"]').selectOption('main');
      await page.locator('select[aria-label="提测类型"]').selectOption('first');
      await click('查询');
      await nav('settings');
      await page.getByText('战队成员', { exact: true }).waitFor();
      await click('赛事策略');
      await click('查看旧平台历史');
      await page.locator('#edit-body select[aria-label="记录类型"]').selectOption('submission');
      await page.locator('#edit-body summary').filter({ hasText: slug }).click();
      await page.locator('#edit-body').getByText('synthetic-v2-receipt', { exact: false }).waitFor();
      assert.equal(await page.locator('#edit-submit').isVisible(), false);
      await page.keyboard.press('Escape');
      await click('修改策略');
      await save('/ledger/policy');
      await click('合规审计');
      await page.getByText('安全与合规审计', { exact: true }).waitFor();
      await click('接入向导');
      await click('签发个人凭证');
      await click('签发凭证');
      const agent = page.locator('#edit-body');
      await agent.getByRole('button', { name: '复制 Agent UUID' }).waitFor();
      assert.match(await agent.locator('code').first().textContent(), /^[0-9a-f-]{36}$/);
      await agent.getByRole('button', { name: '复制私密令牌' }).waitFor();
      await page.locator('#btn-close-edit').click();
      assert.equal(await agent.locator('code').count(), 0);
      for (const label of ['下载浏览器插件', '下载提测 CLI']) {
        const [download] = await Promise.all([
          page.waitForEvent('download'),
          page.getByText(label, { exact: true }).click(),
        ]);
        assert.equal(await download.failure(), null);
      }
      await nav('welcome');
      await click('交接');
      await page.locator('#aw-tasks').getByText('写锁交接', { exact: false }).first().waitFor();
      // Repeat the same operator and hypothesis in an independent batch.
      const screenshot = async (name) => {
        if (env.APEX_SYNTHETIC_SCREENSHOTS)
          await page.screenshot({
            path: env.APEX_SYNTHETIC_SCREENSHOTS + '/ascend-v31-' + name + '.png',
          });
      };
      const saveConfig = async () => {
        await Promise.all([page.waitForEvent('load'), page.locator('#edit-submit').click()]);
        await page.locator('#batch-management').waitFor();
      };
      const batch = page.locator('#batch-switcher');
      assert.equal(await batch.inputValue(), 'b1');
      await nav('settings');
      await click('赛事策略');
      await click('新建赛题批次');
      await fill('name', '第二批');
      await fill('batch_id', 'b2');
      await fill('public_points', '2');
      await fill('total_points', '5');
      await saveConfig();
      assert.equal(await batch.inputValue(), 'b2');
      assert.match(await page.locator('#round-label').textContent(), /阶段 1.*2\/5/);
      assert.equal(await page.getByRole('button', { name: '查看旧平台历史' }).count(), 0);
      const boardMappings = page.locator('#edit-form [name="board_ids"]');
      const entered = slug + ',2,第二批示例,含逗号';
      const mapping = slug + ',public-task-01';
      await click('绑定队名与题目');
      assert.equal(await boardMappings.inputValue(), '');
      await page.locator('#edit-submit').click();
      await page.locator('#modal-edit').waitFor({ state: 'hidden' });
      assert.equal(boardWrites.length, 0);
      await click('绑定队名与题目');
      const invalidMapping = async (value, message) => {
        await fill('board_ids', value);
        await page.locator('#edit-submit').click();
        await page.locator('#edit-error').filter({ hasText: message }).waitFor();
        assert.equal(boardWrites.length, 0);
      };
      await invalidMapping(mapping, '题目列表中没有算子');
      await fill('lines', entered + '\nextra,1,另一个算子');
      await invalidMapping(slug + ',TOTAL', '总榜编号');
      await invalidMapping(mapping + '\nextra,PUBLIC-TASK-01', '不能分配给两题');
      await fill('lines', entered);
      await fill('board_ids', '');
      await save('/dashboard/board');
      await page.getByText('已登记 1 题', { exact: false }).waitFor();
      const plainOp = { op_slug: slug, weight: 2, display_name: '第二批示例,含逗号' };
      assert.deepEqual(boardWrites.at(-1).ops, [plainOp]);
      await click('绑定队名与题目');
      assert.equal(await page.locator('#edit-form [name="lines"]').inputValue(), entered);
      await fill('board_ids', mapping);
      await save('/dashboard/board');
      const bound = page.getByText('已绑定单题榜单 1 题', { exact: false });
      await bound.waitFor();
      assert.deepEqual(boardWrites.at(-1).ops, [{ ...plainOp, board_id: 'public-task-01' }]);
      await click('绑定队名与题目');
      assert.equal(await boardMappings.inputValue(), mapping);
      await page.keyboard.press('Escape');
      await nav('home');
      await page.locator('.op-name').filter({ hasText: slug }).click();
      await page.locator('#dr-body').getByRole('button', { name: '领取写锁' }).waitFor();
      assert.doesNotMatch(await page.locator('#dr-body').textContent(), /请核对小尺寸输入/);
      await click('查重与溯源');
      await page.locator('#dr-body').getByText('没有匹配的审计记录').waitFor();
      const oldNote = '第二批旧版备注 ' + stamp;
      await click('版本与写锁');
      await click('编辑备注');
      await fill('text', oldNote);
      await save('/note');
      await page.locator('#dr-body').getByText(oldNote).waitFor();
      await page.keyboard.press('Escape');
      await nav('kb');
      await page.locator('#view-kb summary').filter({ hasText: test }).waitFor();
      const local = page.locator('#view-kb summary').filter({ hasText: localTitle });
      assert.equal(await local.count(), 0);
      await page.locator('#view-kb select[aria-label="知识范围"]').selectOption('all');
      await local.getByText('历史参考').waitFor();
      await click('逐点实测');
      await page.getByText('暂无预约或实测结论').waitFor();
      await click('预约实测');
      await page.locator('#edit-form [name="op_slug"]').selectOption(slug);
      await fill('hypothesis', test + ' 小尺寸占比');
      await save('/facts/probes');
      await item.getByRole('button', { name: '回填结果' }).click();
      await fill('points', '1,12,9,32x8,fp16\n2,8,8');
      await fill('conclusion', '点 1 的实测耗时更高');
      await save('/result');
      await item.getByText('1.333 ×').waitFor();
      await screenshot('public');
      await nav('settings');
      await click('赛事策略');
      // A fresh tab in the same workspace starts in b1 and tracks its own revision.
      const other = await context.newPage();
      other.setDefaultTimeout(8000);
      await other.goto(url.origin + '/manage#settings');
      const otherBatch = other.locator('#batch-switcher');
      await otherBatch.waitFor();
      assert.equal(await otherBatch.inputValue(), 'b1');
      assert.equal(await batch.inputValue(), 'b2');
      await Promise.all([other.waitForEvent('load'), otherBatch.selectOption('b2')]);
      await other.locator('#nav-kb').click();
      await other.getByRole('button', { name: '逐点实测', exact: true }).click();
      await other.getByRole('button', { name: '预约实测', exact: true }).click();
      await other.locator('#edit-form [name="op_slug"]').selectOption(slug);
      await other.locator('#edit-form [name="hypothesis"]').fill(test + ' 过期阶段预约');
      await click('开始下一阶段');
      await fill('label', '追加两个公开点');
      await fill('public_points', '4');
      await saveConfig();
      assert.match(await page.locator('#round-label').textContent(), /阶段 2.*4\/5/);
      assert.equal(await page.locator('.round-history li').count(), 2);
      const [stale] = await Promise.all([
        other.waitForResponse(
          (r) => r.url().endsWith('/facts/probes') && r.request().method() === 'POST',
        ),
        other.locator('#edit-submit').click(),
      ]);
      assert.equal(stale.status(), 409);
      assert.equal((await stale.json()).code, 'BATCH_CHANGED');
      await other.locator('#edit-error').filter({ hasText: '请重新加载后核对' }).waitFor();
      await other.keyboard.press('Escape');
      await Promise.all([other.waitForEvent('load'), other.locator('#btn-global-refresh').click()]);
      await otherBatch.waitFor();
      assert.equal(await otherBatch.inputValue(), 'b2');
      assert.match(await other.locator('#round-label').textContent(), /阶段 2.*4\/5/);
      await other.close();
      await screenshot('rounds');
      await page.setViewportSize({ width: 390, height: 844 });
      const right = await page.locator('.personal').boundingBox();
      const picker = await page.locator('#batch-picker').boundingBox();
      assert.ok(picker.x + picker.width <= right.x);
      await screenshot('mobile');
      await page.setViewportSize({ width: 1340, height: 940 });
      await nav('kb');
      await click('逐点实测');
      await page.getByText('暂无预约或实测结论').waitFor();
      await page.locator('#view-kb select[aria-label="评测阶段"]').selectOption('1');
      await item.getByText('历史记录，只读').waitFor();
      assert.equal(await page.getByRole('button', { name: '预约实测' }).count(), 0);
      await nav('settings');
      await click('赛事策略');
      await click('绑定队名与题目');
      assert.equal(await boardMappings.inputValue(), '');
      await fill('board_ids', slug + ',round-two-board');
      await save('/dashboard/board');
      await bound.waitFor();
      await click('创建题目新版');
      await page.locator('#edit-form [name="op_slug"]').selectOption(slug);
      await fill('reason', '更新模板和算子规格');
      await saveConfig();
      // The version registry keeps the operator discoverable without a current board or ledger entry.
      await click('绑定队名与题目');
      assert.equal(await boardMappings.inputValue(), '');
      await fill('lines', '');
      await save('/dashboard/board');
      await nav('home');
      await page.locator('.op-name').filter({ hasText: slug }).click();
      const version = page.locator('#dr-body select[aria-label="题目版本"]');
      assert.equal(await version.inputValue(), '2');
      await page.locator('#dr-body').getByText('暂无备注').waitFor();
      const newNote = '第二批新版备注 ' + stamp;
      await click('编辑备注');
      await fill('text', newNote);
      await save('/note');
      await page.locator('#dr-body').getByText(newNote).waitFor();
      await version.selectOption('1');
      await page.locator('#dr-body').getByText('历史题版，只读').waitFor();
      await page.locator('#dr-body').getByText(oldNote).waitFor();
      assert.equal(await page.locator('#dr-body').getByText(newNote).count(), 0);
      assert.equal(await page.locator('#dr-body').getByRole('button', { name: '编辑备注' }).count(), 0);
      assert.equal(await page.locator('#dr-body').getByRole('button', { name: '领取写锁' }).count(), 0);
      await page.locator('#dr-body').getByRole('button', { name: '逐点实测' }).click();
      await page.locator('#dr-body select[aria-label="评测阶段"]').selectOption('1');
      await page.locator('#dr-body .probe').getByText('1.333 ×').waitFor();
      assert.equal(await page.locator('#dr-body').getByRole('button', { name: '预约实测' }).count(), 0);
      await page.keyboard.press('Escape');
      await Promise.all([page.waitForEvent('load'), batch.selectOption('b1')]);
      await page.locator('.op-name').filter({ hasText: slug }).click();
      await page.locator('#dr-body').getByText(test, { exact: false }).waitFor();
      assert.equal(await version.inputValue(), '1');
      await page.keyboard.press('Escape');
      await nav('kb');
      await click('探针事实');
      await item.locator('progress').first().waitFor();
      if (env.APEX_SYNTHETIC_SWITCHED_LOGIN) {
        const switched = JSON.parse(await readFile(env.APEX_SYNTHETIC_SWITCHED_LOGIN, 'utf8'));
        await logout();
        await login(switched);
        assert.equal(await batch.inputValue(), 'b2');
        assert.match(await page.locator('#round-label').textContent(), /阶段 1.*10\/50/);
        // Simulate the old entry's implicit b1 preference on a pre-handover tab.
        await page.evaluate(() => {
          history.replaceState({ workspace: history.state.workspace, batch: 'b1' }, '');
        });
        await page.reload();
        await page.locator('#aw-count').waitFor();
        assert.equal(await batch.inputValue(), 'b2');
        await nav('home');
        await click('编辑公告');
        await fill('text', '第二批公告');
        await save('/dashboard/announcement');
        await page.locator('#announcement').getByText('第二批公告').waitFor();

        // Only the two initial reads simulate a tab left open before the switch.
        // Its real write must stay pinned to b1, fail and never replay against b2.
        const old = await context.newPage();
        old.setDefaultTimeout(8000);
        await old.route(
          '**/api/v1/batches',
          async (route) => {
            const response = await route.fetch();
            const first = (await response.json()).items.find((b) => b.batch_id === 'b1');
            await route.fulfill({
              response,
              json: { items: [{ ...first, read_only: false }], default_batch_id: 'b1' },
            });
          },
          { times: 1 },
        );
        await old.route(
          '**/api/v1/dashboard',
          async (route) => {
            const response = await route.fetch();
            const json = await response.json();
            json.batch.read_only = false;
            await route.fulfill({ response, json });
          },
          { times: 1 },
        );
        await old.goto(url.origin + '/manage#home');
        await old.locator('#edit-announcement').click();
        await old.locator('#edit-form [name="text"]').fill('失效的第一批草稿');
        const [denied] = await Promise.all([
          old.waitForResponse('**/api/v1/dashboard/announcement'),
          old.locator('#edit-submit').click(),
        ]);
        assert.equal(denied.request().headers()['x-apex-batch'], 'b1');
        assert.equal(denied.status(), 409);
        assert.equal((await denied.json()).code, 'BATCH_READ_ONLY');
        await old.locator('#edit-error').filter({ hasText: '已转为只读' }).waitFor();
        await old.keyboard.press('Escape');
        await old.locator('#retry-page').click();
        await old.locator('#announcement').getByText('第二批公告').waitFor();
        assert.equal(await old.locator('#batch-switcher').inputValue(), 'b2');
        await old.close();

        const noActions = async (names) => {
          for (const name of names)
            assert.equal(await page.getByRole('button', { name, exact: true }).count(), 0, name);
        };
        const archive = page.locator('#batch-archive');
        await Promise.all([page.waitForEvent('load'), batch.selectOption('b1')]);
        await archive.getByText(/第一批只读/).waitFor();
        await page.reload();
        await archive.waitFor();
        assert.equal(await batch.inputValue(), 'b1');
        await page.locator('.op-name').filter({ hasText: slug }).click();
        await page.locator('#dr-body').getByText('历史批次，只读').waitFor();
        await noActions(['编辑备注', '领取写锁', '主号提测', '推进黄金版', '回滚至黄金版']);
        await page.keyboard.press('Escape');
        await noActions(['编辑公告', '同步榜单', '接入向导']);
        await nav('kb');
        await page.locator('#view-kb select[aria-label="审核状态"]').selectOption('pending');
        await page.locator('#view-kb summary').filter({ hasText: '第一批待审结论' }).click();
        await noActions(['提交知识', '审核发布', '驳回', '接入向导']);
        await click('探针事实');
        await page.locator('#view-kb select[aria-label="算子"]').selectOption(slug);
        await page.locator('.probe').filter({ hasText: '第一批预约' }).waitFor();
        await noActions(['预约探针', '回填结果', '探针号提测']);
        await nav('compute');
        await page.locator('#view-compute select[aria-label="轨道"]').selectOption('main');
        await page.locator('#view-compute').getByText('没有匹配的提测记录').waitFor();
        await nav('settings');
        await page.locator('#view-settings select[aria-label="源码授权算子"]').selectOption(slug);
        await page.locator('#view-settings').getByText('未授权', { exact: true }).waitFor();
        await noActions(['授权读取', '收回授权', '更改角色', '邀请成员', '接入向导']);
        await click('赛事策略');
        await page.locator('#batch-management').waitFor();
        await noActions([
          '开始下一阶段',
          '创建题目新版',
          '新建赛题批次',
          '修改策略',
          '绑定队名与题目',
          '登记可信参考',
        ]);
        await click('查看旧平台历史');
        await page.locator('#edit-body summary').filter({ hasText: slug }).click();
        await page
          .locator('#edit-body')
          .getByText(/synthetic-v2-receipt/)
          .waitFor();
        await page.keyboard.press('Escape');
        await screenshot('archived');
        await page.setViewportSize({ width: 390, height: 844 });
        const archivedPicker = await page.locator('#batch-picker').boundingBox();
        const personal = await page.locator('.personal').boundingBox();
        assert.ok(archivedPicker.x + archivedPicker.width <= personal.x);
        await screenshot('archived-mobile');
        await Promise.all([page.waitForEvent('load'), click('切回第二批')]);
        await batch.waitFor();
        assert.equal(await batch.inputValue(), 'b2');
        await page.getByRole('button', { name: '开始下一阶段' }).waitFor();
        await Promise.all([page.waitForEvent('load'), batch.selectOption('b1')]);
        await archive.waitFor();
        await logout();
        await login(switched);
        assert.equal(await batch.inputValue(), 'b2');
      }
      assert.deepEqual(failures, []);
    } finally {
      await browser.close();
    }
  });
}
