import { AlertTriangle, RefreshCw } from 'lucide-react';

interface ErrorBlockProps {
  title?: string;
  message?: string;
  onRetry?: () => void;
  compact?: boolean;
}

export function ErrorBlock({
  title = '数据加载受限',
  message = '该区块暂时不可用，已静默隔离不影响其他模块',
  onRetry,
  compact = false,
}: ErrorBlockProps) {
  if (compact) {
    return (
      <div
        role="alert"
        className="flex items-center justify-between gap-2 rounded border border-[#F59E0B]/25 bg-[#F59E0B]/8 px-2.5 py-1.5 text-xs text-[#F59E0B]"
      >
        <div className="flex items-center gap-1.5 truncate">
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" strokeWidth={1.5} />
          <span className="truncate">{title}：{message}</span>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="inline-flex shrink-0 items-center gap-1 rounded border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-2 py-0.5 text-[11px] font-medium text-[#F59E0B] hover:bg-[#F59E0B]/20 cursor-pointer"
          >
            <RefreshCw className="h-3 w-3" strokeWidth={1.5} />
            重试
          </button>
        )}
      </div>
    );
  }

  return (
    <div
      role="alert"
      className="flex flex-col items-center justify-center gap-2 rounded-md border border-white/[0.07] bg-[#0C0F16] px-4 py-6 text-center"
    >
      <AlertTriangle className="h-5 w-5 text-[#F59E0B]" strokeWidth={1.5} />
      <div className="text-xs font-medium text-[#F1F5F9]">{title}</div>
      <div className="max-w-sm text-[11px] text-[#94A3B8]">{message}</div>
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          className="mt-1 inline-flex items-center gap-1.5 rounded border border-white/[0.12] bg-[#171D2A] px-2.5 py-1 text-xs font-medium text-[#F1F5F9] hover:border-[#3B82F6]/60 hover:bg-[#1E2638] cursor-pointer"
        >
          <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.5} />
          就地重试
        </button>
      )}
    </div>
  );
}
