// 后端 API 封装

const json = (res) => res.json().catch(() => ({}));

// 所有写请求都带一个自定义头：跨站表单/脚本无法设置它，浏览器会先发 CORS
// 预检，而本服务没有开放 CORS，因此可以挡住借浏览器发起的 CSRF。
const mutate = (input, init = {}) => {
  const headers = new Headers(init.headers || {});
  headers.set("X-WebUI-Request", "1");
  return fetch(input, { ...init, headers });
};

// 统一检查响应状态：非 2xx 时抛出后端 detail（或默认消息），避免前端拿到无效数据崩溃
const check = async (res, msg) => {
  const data = await json(res);
  if (!res.ok) {
    // pydantic 校验失败（如 URL 超长）的 detail 是数组，取首条 msg；否则为字符串
    const detail = data.detail;
    const detailMsg = Array.isArray(detail) ? detail[0]?.msg : detail;
    throw new Error(detailMsg || msg);
  }
  return data;
};

export const api = {
  formats: () => fetch("/api/formats").then((r) => check(r, "加载格式失败")),

  presets: () => fetch("/api/presets").then((r) => check(r, "加载附加选项失败")),

  download: (url, format, preset) =>
    mutate("/api/download", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, format, preset: preset || null }),
    }).then((r) => check(r, "下载失败")),

  tasks: (limit) =>
    fetch(`/api/tasks${limit ? `?limit=${limit}` : ""}`).then((r) =>
      check(r, "加载任务失败")
    ),

  // 失败任务诊断：日志末尾与复现命令
  taskDiagnostics: (id, tail = 200) =>
    fetch(
      `/api/tasks/${encodeURIComponent(id)}/diagnostics?tail=${encodeURIComponent(tail)}`
    ).then((r) => check(r, "加载任务诊断失败")),

  files: () => fetch("/api/files").then((r) => check(r, "加载文件失败")),

  cancelTask: (id) =>
    mutate(`/api/tasks/${encodeURIComponent(id)}/cancel`, { method: "POST" }).then(
      (r) => check(r, "取消失败")
    ),

  // 删除单个已结束任务（失败/取消的任务会连带清理任务目录）
  removeTask: (id) =>
    mutate(`/api/tasks/${encodeURIComponent(id)}`, { method: "DELETE" }).then(
      (r) => check(r, "删除任务失败")
    ),

  // 清理全部已结束任务
  cleanupTasks: () =>
    mutate("/api/tasks/cleanup", { method: "POST" }).then((r) =>
      check(r, "清理任务失败")
    ),

  deleteFile: (name) =>
    mutate(`/api/files/${encodeURIComponent(name)}`, { method: "DELETE" }).then(
      (r) => check(r, "删除失败")
    ),

  cookieStatus: () =>
    fetch("/api/cookies/status").then((r) => check(r, "加载 Cookie 状态失败")),

  uploadCookie: (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return mutate("/api/cookies", { method: "POST", body: fd }).then((r) =>
      check(r, "上传失败")
    );
  },

  deleteCookie: () =>
    mutate("/api/cookies", { method: "DELETE" }).then((r) => check(r, "清除失败")),

  // 代理状态 / 保存 / 清除 / 连通性测试
  proxyStatus: () =>
    fetch("/api/proxy").then((r) => check(r, "加载代理状态失败")),

  saveProxy: (url) =>
    mutate("/api/proxy", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    }).then((r) => check(r, "保存代理失败")),

  deleteProxy: () =>
    mutate("/api/proxy", { method: "DELETE" }).then((r) => check(r, "清除代理失败")),

  testProxy: (url) =>
    mutate("/api/proxy/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // 传了地址就测这个地址（不必先保存），否则测已保存的代理
      body: JSON.stringify(url ? { url } : {}),
    }).then((r) => check(r, "测试代理失败")),

  about: () => fetch("/api/about").then((r) => check(r, "加载关于信息失败")),
};
