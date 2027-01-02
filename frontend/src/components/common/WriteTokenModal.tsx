import { useEffect, useRef, useState } from 'react';
import { KeyRound, ShieldAlert, X } from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';
import { getAlphaWriteToken } from '@/lib/api';

export function WriteTokenModal() {
  const { tokenModalOpen, tokenModalReason, closeTokenModal, saveWriteToken } = useTerminal();
  const [value, setValue] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (tokenModalOpen) {
      setValue(getAlphaWriteToken());
      window.setTimeout(() => inputRef.current?.focus(), 10);
    }
  }, [tokenModalOpen]);

  if (!tokenModalOpen) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="配置写操作口令"
      onClick={closeTokenModal}
      className="fixed inset-0 z-[80] flex items-center justify-center bg-black/70 px-4"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-[420px] rounded-lg border border-white/[0.12] bg-[#11151E] shadow-2xl shadow-black/80"
      >
        <div className="flex items-center justify-between border-b border-white/[0.07] px-4 py-3">
          <div className="flex items-center gap-2">
            <KeyRound className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
            <h2 className="text-[13px] font-semibold text-[#F1F5F9]">写操作口令（X-Alpha-Token）</h2>
          </div>
          <button
            type="button"
            onClick={closeTokenModal}
            aria-label="关闭"
            className="text-[#64748B] hover:text-[#F1F5F9] cursor-pointer"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            saveWriteToken(value);
          }}
          className="p-4 space-y-3"
        >
          {tokenModalReason && (
            <div className="flex items-start gap-2 rounded border border-[#F43F5E]/30 bg-[#F43F5E]/10 px-3 py-2 text-xs text-[#FDA4AF]">
              <ShieldAlert className="h-4 w-4 shrink-0 text-[#F43F5E] mt-0.5" strokeWidth={1.5} />
              <span>{tokenModalReason}</span>
            </div>
          )}

          <p className="text-xs leading-relaxed text-[#94A3B8]">
            所有非 GET 写操作（调池、模拟下单、策略保存、数据同步）将自动附带{' '}
            <code className="num rounded bg-[#0C0F16] px-1 py-0.5 text-[#F1F5F9]">X-Alpha-Token</code>{' '}
            请求头。口令仅保存在当前标签页的{' '}
            <code className="num rounded bg-[#0C0F16] px-1 py-0.5 text-[#F1F5F9]">sessionStorage</code>
            ，关闭页面自动清除。
          </p>

          <div>
            <label htmlFor="alpha-write-token-input" className="block text-[11px] font-medium text-[#94A3B8] mb-1">
              口令内容
            </label>
            <input
              ref={inputRef}
              id="alpha-write-token-input"
              type="password"
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder="留空保存即清除当前会话口令"
              className="num w-full rounded border border-white/[0.12] bg-[#0C0F16] px-3 py-2 text-xs text-[#F1F5F9] placeholder-[#64748B] focus:border-[#3B82F6] focus:outline-none"
            />
          </div>

          <div className="flex items-center justify-between pt-1">
            <button
              type="button"
              onClick={() => saveWriteToken('')}
              className="rounded border border-white/[0.09] bg-transparent px-3 py-1.5 text-xs text-[#94A3B8] hover:border-[#F43F5E]/40 hover:text-[#F43F5E] cursor-pointer"
            >
              清除口令
            </button>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={closeTokenModal}
                className="rounded border border-white/[0.09] bg-[#171D2A] px-3 py-1.5 text-xs text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
              >
                取消
              </button>
              <button
                type="submit"
                className="rounded bg-[#3B82F6] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] cursor-pointer"
              >
                解锁保存
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}
