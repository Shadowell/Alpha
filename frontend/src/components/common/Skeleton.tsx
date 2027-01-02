export function SkeletonBar({ className = 'h-4 w-full' }: { className?: string }) {
  return <div className={`skeleton-shimmer rounded ${className}`} aria-hidden="true" />;
}

export function SkeletonCard({ lines = 3, className = '' }: { lines?: number; className?: string }) {
  return (
    <div className={`terminal-panel p-3 space-y-2.5 ${className}`} aria-busy="true" aria-label="加载中">
      <SkeletonBar className="h-3.5 w-1/3" />
      {Array.from({ length: lines }).map((_, idx) => (
        <SkeletonBar
          key={idx}
          className={`h-3 ${idx === lines - 1 ? 'w-2/3' : 'w-full'}`}
        />
      ))}
    </div>
  );
}

export function SkeletonTable({ rows = 6 }: { rows?: number }) {
  return (
    <div className="space-y-1.5 p-2" aria-busy="true" aria-label="加载数据表">
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="grid grid-cols-6 gap-2 items-center py-1.5">
          <SkeletonBar className="h-3.5 col-span-2" />
          <SkeletonBar className="h-3.5" />
          <SkeletonBar className="h-3.5" />
          <SkeletonBar className="h-3.5" />
          <SkeletonBar className="h-3.5" />
        </div>
      ))}
    </div>
  );
}
