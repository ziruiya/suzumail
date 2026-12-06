// 店面 API 客户端：全部价格/状态以后端返回为准，前端只展示。
async function call(path, options = {}) {
  const resp = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok) {
    const err = new Error((data && data.error) || `http_${resp.status}`);
    err.code = (data && data.error) || `http_${resp.status}`;
    err.status = resp.status;
    throw err;
  }
  return data;
}

export const api = {
  featured: () => call("/api/v1/sales/featured"),
  availability: (name, signal) =>
    call(`/api/v1/sales/availability?name=${encodeURIComponent(name)}`, { signal }),
  session: () => call("/api/v1/sales/session"),
  preclaim: (name) =>
    call("/api/v1/sales/preclaims", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  releasePreclaim: () =>
    call("/api/v1/sales/preclaims", { method: "DELETE" }),
  startRecovery: (email) =>
    call("/api/v1/sales/recovery-verifications", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  // 恢复邮箱登记（2026-12-06 改令）：只登记不验证，结账用。
  registerRecovery: (email) =>
    call("/api/v1/sales/recovery-identities", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  confirmRecovery: (token) =>
    call("/api/v1/sales/recovery-verifications/confirm", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  createOrder: (payload) =>
    call("/api/v1/sales/orders", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  order: (orderNo) => call(`/api/v1/sales/orders/${encodeURIComponent(orderNo)}`),
  startAttempt: (orderNo, paymentType) =>
    call(`/api/v1/sales/orders/${encodeURIComponent(orderNo)}/payment-attempts`, {
      method: "POST",
      body: JSON.stringify({ payment_type: paymentType }),
    }),
  renewalAccess: (address) =>
    call("/api/v1/sales/renewal-access", {
      method: "POST",
      body: JSON.stringify({ address }),
    }),
  renewalBind: (token) =>
    call("/api/v1/sales/renewal-access/bind", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  renewalInfo: () => call("/api/v1/sales/renewal"),
  renewalOrder: (payload) =>
    call("/api/v1/sales/renewal-orders", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  passwordReset: (address) =>
    call("/api/v1/sales/password-resets", {
      method: "POST",
      body: JSON.stringify({ address }),
    }),
  resetState: (token) =>
    call("/api/v1/sales/password-resets/state", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  resetConfirm: (payload) =>
    call("/api/v1/sales/password-resets/confirm", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};

export const LOGIN_URL = "https://login.nopei.com";

// 账户访问令牌读取（SALES-05 / M-08）：规范链接把令牌放在片段
// （#token=…，不上送服务器、不进日志）；兼容旧查询串链接。读到后
// 立即把地址栏抹成裸路径，令牌不留在可见 URL 里。
export function readAccessToken() {
  let token = "";
  const hash = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  token = hash.get("token") || "";
  if (!token) {
    token = new URLSearchParams(window.location.search).get("token") || "";
  }
  if (token) {
    window.history.replaceState({}, "", window.location.pathname);
  }
  return token;
}

export function navigate(path) {
  window.history.pushState({}, "", path);
  window.dispatchEvent(new PopStateEvent("popstate"));
}
