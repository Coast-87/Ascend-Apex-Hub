const form = document.querySelector('form');
const agent = document.getElementById('agent');
const write = document.getElementById('write');
const error = document.getElementById('error');

function resetWrite() {
  write.hidden = agent.selectedOptions[0]?.dataset.write !== 'yes';
  form.elements.write.checked = false;
}

agent.addEventListener('change', resetWrite);
resetWrite();

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const data = new URLSearchParams(new FormData(form));
  data.set('decision', event.submitter?.value || 'deny');
  const buttons = form.querySelectorAll('button');
  buttons.forEach(button => { button.disabled = true; });
  try {
    const response = await fetch('/oauth/authorize' + location.search, {
      method: 'POST',
      headers: { 'X-Apex-Requested-With': 'web' },
      credentials: 'same-origin',
      redirect: 'error',
      body: data,
    });
    if (!response.ok) throw new Error();
    const { redirect_uri } = await response.json();
    location.replace(redirect_uri);
  } catch {
    error.textContent = '授权未完成。请检查登录状态、当前战队和 Agent 权限后重新连接。';
    error.hidden = false;
    buttons.forEach(button => { button.disabled = false; });
  }
});
