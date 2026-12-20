import { useCallback, useRef, useState } from 'react';
import type React from 'react';

interface UsePullToRefreshOptions {
  onRefresh: () => Promise<void> | void;
  threshold?: number;
  maxPull?: number;
}

export function usePullToRefresh({
  onRefresh,
  threshold = 64,
  maxPull = 104,
}: UsePullToRefreshOptions) {
  const [pullDistance, setPullDistance] = useState(0);
  const [isRefreshing, setIsRefreshing] = useState(false);

  const startYRef = useRef<number | null>(null);
  const pullingRef = useRef(false);

  const triggerRefresh = useCallback(async () => {
    if (isRefreshing) return;
    setIsRefreshing(true);
    try {
      await onRefresh();
    } finally {
      setIsRefreshing(false);
      setPullDistance(0);
    }
  }, [isRefreshing, onRefresh]);

  const onTouchStart = useCallback(
    (e: React.TouchEvent<HTMLElement>) => {
      if (isRefreshing) return;
      const target = e.currentTarget;
      if (target.scrollTop <= 0 && e.touches.length === 1) {
        startYRef.current = e.touches[0].clientY;
        pullingRef.current = true;
      } else {
        startYRef.current = null;
        pullingRef.current = false;
      }
    },
    [isRefreshing]
  );

  const onTouchMove = useCallback(
    (e: React.TouchEvent<HTMLElement>) => {
      if (!pullingRef.current || startYRef.current === null || isRefreshing) {
        return;
      }
      if (e.currentTarget.scrollTop > 0) {
        pullingRef.current = false;
        setPullDistance(0);
        return;
      }
      const delta = e.touches[0].clientY - startYRef.current;
      if (delta > 12) {
        const damped = Math.min(maxPull, Math.round((delta - 12) * 0.5));
        setPullDistance(damped);
      } else {
        setPullDistance(0);
      }
    },
    [isRefreshing, maxPull]
  );

  const onTouchEnd = useCallback(() => {
    if (!pullingRef.current) return;
    pullingRef.current = false;
    startYRef.current = null;
    if (pullDistance >= threshold && !isRefreshing) {
      void triggerRefresh();
    } else {
      setPullDistance(0);
    }
  }, [isRefreshing, pullDistance, threshold, triggerRefresh]);

  return {
    pullDistance,
    isRefreshing,
    readyToRelease: pullDistance >= threshold,
    triggerRefresh,
    touchHandlers: {
      onTouchStart,
      onTouchMove,
      onTouchEnd,
    },
  };
}
