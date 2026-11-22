import React, { useEffect, useState } from "react";
import {
  Button,
  Modal,
  ModalBody,
  ModalContent,
  ModalFooter,
  ModalHeader,
  Spinner,
  addToast,
} from "@heroui/react";
import { Check, Copy } from "@phosphor-icons/react";
import { api } from "../api.js";

// 非 HTTPS / 无 Clipboard API 时，用隐藏 textarea + execCommand 兜底。
// 复现命令通常很长，用户手动选中容易漏字符。
async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 浏览器拒绝（例如权限策略）时继续走兜底
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  return ok;
}

export default function TaskDiagnosticsModal({ task, isOpen, onOpenChange }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!isOpen || !task?.id) return;
    let cancelled = false;
    setLoading(true);
    setData(null);
    setLoadError("");
    setCopied(false);
    api
      .taskDiagnostics(task.id, 200)
      .then((result) => {
        if (!cancelled) setData(result);
      })
      .catch((e) => {
        if (!cancelled) setLoadError(e.message || "加载任务诊断失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isOpen, task?.id]);

  async function handleCopy() {
    if (!data?.reproduce_command) return;
    const ok = await copyText(data.reproduce_command);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } else {
      addToast({
        title: "复制失败",
        description: "请手动选中命令复制",
        color: "danger",
      });
    }
  }

  return (
    <Modal
      isOpen={isOpen}
      onOpenChange={onOpenChange}
      size="3xl"
      scrollBehavior="inside"
      backdrop="blur"
    >
      <ModalContent>
        {(onClose) => (
          <>
            <ModalHeader className="text-white flex flex-col gap-1">
              <span>任务诊断</span>
              <span className="text-xs font-normal text-slate-400 break-all">
                {task?.url}
              </span>
            </ModalHeader>
            <ModalBody>
              {loading ? (
                <div className="flex items-center gap-2 text-sm text-slate-400">
                  <Spinner size="sm" /> 正在读取日志…
                </div>
              ) : loadError ? (
                <p className="text-sm text-red-400 break-all">{loadError}</p>
              ) : (
                <div className="flex flex-col gap-4">
                  <section className="flex flex-col gap-2">
                    <h3 className="text-sm font-semibold text-slate-200">
                      yt-dlp 日志
                      {data?.log_truncated && (
                        <span className="ml-2 text-xs font-normal text-amber-400">
                          已截断，仅显示末尾 200 行
                        </span>
                      )}
                    </h3>
                    {data?.log_available ? (
                      <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-[#26304a] bg-[#0d1422] p-3 text-xs leading-relaxed text-slate-300 font-mono-ui">
                        {data.log}
                      </pre>
                    ) : (
                      <p className="rounded-lg border border-[#26304a] bg-[#0d1422] p-3 text-xs text-slate-400">
                        该任务没有落盘日志。日志只在下载或后期处理出现异常时保存；可复制下方命令在容器里重跑。
                      </p>
                    )}
                  </section>

                  <section className="flex flex-col gap-2">
                    <h3 className="text-sm font-semibold text-slate-200">复现命令</h3>
                    {data?.preset && (
                      <p className="text-xs text-amber-400 break-all">
                        该任务使用了附加预设「{data.preset}」；复现命令只含基础格式参数，不含预设与全局选项。
                      </p>
                    )}
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-[#26304a] bg-[#0d1422] p-3 text-xs leading-relaxed text-slate-300 font-mono-ui">
                      {data?.reproduce_command || "—"}
                    </pre>
                    <p className="text-xs text-slate-500">
                      在运行本服务的容器里执行；代理密码通过读取文件传入，命令本身不含明文。
                    </p>
                  </section>
                </div>
              )}
            </ModalBody>
            <ModalFooter>
              <Button variant="light" onPress={onClose}>
                关闭
              </Button>
              <Button
                color="primary"
                variant="flat"
                isDisabled={!data?.reproduce_command}
                onPress={handleCopy}
                startContent={
                  copied ? (
                    <Check size={14} weight="bold" aria-hidden="true" />
                  ) : (
                    <Copy size={14} weight="bold" aria-hidden="true" />
                  )
                }
              >
                {copied ? "已复制" : "复制复现命令"}
              </Button>
            </ModalFooter>
          </>
        )}
      </ModalContent>
    </Modal>
  );
}
