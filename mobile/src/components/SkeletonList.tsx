interface SkeletonListProps {
  variant?: 'home' | 'list';
  count?: number;
}

export function SkeletonList({ variant = 'list', count = 4 }: SkeletonListProps) {
  if (variant === 'home') {
    return (
      <div aria-busy="true" aria-label="Loading">
        <div className="metric-grid-2">
          <div className="card skeleton-card" style={{ minHeight: 108 }}>
            <div className="skeleton-line w-40" />
            <div className="skeleton-line lg w-75" style={{ marginTop: 12 }} />
            <div className="skeleton-line sm w-35" style={{ marginTop: 10 }} />
          </div>
          <div className="card skeleton-card" style={{ minHeight: 108 }}>
            <div className="skeleton-line w-45" />
            <div className="skeleton-line lg w-70" style={{ marginTop: 12 }} />
            <div className="skeleton-line sm w-35" style={{ marginTop: 10 }} />
          </div>
        </div>
        <div className="card skeleton-card" style={{ marginTop: 12, minHeight: 96 }}>
          <div className="skeleton-line w-50" />
          <div className="skeleton-line lg w-60" style={{ marginTop: 10 }} />
        </div>
      </div>
    );
  }

  return (
    <div className="list-stack" aria-busy="true" aria-label="Loading">
      {Array.from({ length: count }).map((_, idx) => (
        <div key={idx} className="item-card skeleton-card" style={{ minHeight: 92 }}>
          <div className="skeleton-line w-65" />
          <div className="skeleton-line sm w-45" style={{ marginTop: 8 }} />
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(3, minmax(0, 1fr))',
              gap: 10,
              marginTop: 12,
            }}
          >
            <div className="skeleton-line sm" />
            <div className="skeleton-line sm" />
            <div className="skeleton-line sm" />
          </div>
        </div>
      ))}
    </div>
  );
}
