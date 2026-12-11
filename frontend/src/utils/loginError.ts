// Hands a sign-in failure reason to the login page, which may only render
// after a redirect or re-render (e.g. SecureRoute swapping in <Login />).
// sessionStorage so it never outlives the tab; read once, then removed.
const LOGIN_ERROR_KEY = 'loginError';

export function setLoginError(message: string): void {
  try {
    sessionStorage.setItem(LOGIN_ERROR_KEY, message);
  } catch {
    // Storage unavailable: the login page just shows without a reason.
  }
}

export function takeLoginError(): string | null {
  try {
    const message = sessionStorage.getItem(LOGIN_ERROR_KEY);
    sessionStorage.removeItem(LOGIN_ERROR_KEY);
    return message;
  } catch {
    return null;
  }
}
