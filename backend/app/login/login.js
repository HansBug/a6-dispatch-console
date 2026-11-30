const form = document.querySelector('form')
const button = form.querySelector('button')
const error = document.getElementById('error')
form.addEventListener('submit', async (event) => {
  event.preventDefault()
  if (button.disabled) return
  button.disabled = true
  button.textContent = '正在登录…'
  error.hidden = true
  try {
    const response = await fetch('/api/session/login', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: form.elements.username.value.trim(), password: form.elements.password.value }),
      signal: AbortSignal.timeout(20000),
    })
    if (!response.ok) {
      if (response.status === 401) throw new Error('用户名或密码不正确。')
      if (response.status === 429) throw new Error('尝试次数过多，请稍后再试。')
      throw new Error('工作区暂时无法登录，请稍后重试。')
    }
    form.reset()
    try { localStorage.setItem('a6-workspace-session-change', String(Date.now())) } catch { /* storage disabled */ }
    location.replace('/' + location.hash)
  } catch (reason) {
    error.textContent = reason instanceof TypeError || reason.name === 'TimeoutError'
      ? '无法连接工作区服务，请重试。' : reason.message
    error.hidden = false
    form.elements.password.value = ''
    form.elements.password.focus()
    button.disabled = false
    button.textContent = '登录'
  }
})
