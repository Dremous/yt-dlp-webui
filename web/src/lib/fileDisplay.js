// 文件列表展示名：后端已返回 display_name 时直接用；旧接口没有该字段时，
// 兜底去掉 `<8位任务ID>/` 前缀。只处理 8 位十六进制，避免误删普通目录。
const TASK_DIR_PREFIX_RE = /^[0-9a-f]{8}\//i;

export function getFileDisplayName(file) {
  if (!file) return "";
  if (file.display_name) return file.display_name;
  return String(file.name || "").replace(TASK_DIR_PREFIX_RE, "");
}
