import { AlertCircle, CheckCircle2, Info, X } from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';

const VARIANT_STYLES = {
  info: 'border-[#3B82F6]/35 bg-[#11151E] text-[#F1F5F9]',
  success: 'border-[#10B981]/35 bg-[#11151E] text-[#F1F5F9]',
  warning: 'border-[#F59E0B]/35 bg-[#11151E] text-[#F1F5F9]',
  error: 'border-[#F43F5E]/40 bg-[#11151E] text-[#F1F5F9]',
};

export function ToastContainer() {
  const { toasts, dismissToast } = useTerminal();
  if (!toasts.length) return null;

  return (
    <div
      aria-live="polite"
      className="fixed bottom-4 right-4 z-[90] flex flex-col gap-2 max-w-sm pointer-events-none"
    >
      {toasts.map((t) => (
        <div
          key={t.id}
          className={`pointer-events-auto flex items-start gap-2 rounded-md border px-3 py-2 text-xs shadow-xl shadow-black/50 ${VARIANT_STYLES[t.variant]}`}
        >
          {t.variant === 'success' && (
            <CheckCircle2 className="h-4 w-4 shrink-0 text-[#10B981] mt-0.5" strokeWidth={1.5} />
          )}
          {t.variant === 'error' && (
            <AlertCircle className="h-4 w-4 shrink-0 text-[#F43F5E] mt-0.5" strokeWidth={1.5} />
          )}
          {t.variant === 'warning' && (
            <AlertCircle className="h-4 w-4 shrink-0 text-[#F59E0B] mt-0.5" strokeWidth={1.5} />
          )}
          {t.variant === 'info' && (
            <Info className="h-4 w-4 shrink-0 text-[#3B82F6] mt-0.5" strokeWidth={1.5} />
          )}
          <span className="flex-1 leading-snug">{t.message}</span>
          <button
            type="button"
            aria-label="关闭通知"
            onClick={() => dismissToast(t.id)}
            className="text-[#64748B] hover:text-[#F1F5F9] cursor-pointer"
          >
            <X className="h-3.5 w-3.5" strokeWidth={1.5} />
          </button>
        </div>
      ))}
    </div>
  );
}
