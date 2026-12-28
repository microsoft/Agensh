// The administrator's account in the sign-in form of Agensh's Gitea and Mattermost (agensh/signin.py puts this
// script into both). The link Agensh prints for its user carries the account behind the `#` of the address,
// which a browser keeps to itself: the servers never see it there, and hand it to nobody who opens the page
// without the link.
const signIn = () => {
  const given = new URLSearchParams(location.hash.slice(1))
  const user = given.get('user')
  const password = given.get('password')
  if (!user || !password) {
    return
  }
  // Out of the address bar and the history, on whatever page the link has led to.
  history.replaceState(history.state, '', location.pathname + location.search)
  if (!location.pathname.endsWith('/login')) {
    return
  }

  // As if it was typed: Mattermost's form keeps what its fields hold in a state of its own.
  const type = (field, text) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(field, text)
    field.dispatchEvent(new Event('input', { bubbles: true }))
  }
  const fill = () => {
    const name = document.querySelector('input#user_name, input#input_loginId')
    const secret = document.querySelector('input#password, input#input_password-input')
    if (!name || !secret) {
      return false
    }
    if (name.value !== user || secret.value !== password) {
      type(name, user)
      type(secret, password)
      return false // looked at again: Mattermost's form takes back what is typed in the moment it is drawn
    }
    const remember = document.querySelector('input[type="checkbox"][name="remember"]')
    if (remember) {
      remember.checked = true
    }
    secret.focus()

    return true
  }

  // The form may be drawn after this has run (Mattermost draws its own).
  const until = Date.now() + 60_000
  const look = setInterval(() => (fill() || Date.now() > until) && clearInterval(look), 50)
}
signIn()
// Followed on the page it leads to, the link does not load that again.
addEventListener('hashchange', signIn)
