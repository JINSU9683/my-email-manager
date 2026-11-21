// Source: https://github.com/ibelick/prompt-kit/blob/5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a/components/prompt-kit/loader.tsx
// Commit: 5a9496635cc0e1bf7679fe2a9e35d9b36b99c08a (MIT).
"use client"

import { cn } from "@/lib/utils"
// Local: React automatic JSX runtime needs no value import.

// Local: retain the circular variant used by tool rows; omit unused animation variants.
export function CircularLoader({
  className,
  size = "md",
}: {
  className?: string
  size?: "sm" | "md" | "lg"
}) {
  const sizeClasses = {
    sm: "size-4",
    md: "size-5",
    lg: "size-6",
  }

  return (
    <div
      className={cn(
        "border-primary animate-spin rounded-full border-2 border-t-transparent",
        sizeClasses[size],
        className
      )}
    >
      <span className="sr-only">실행 중</span>
    </div>
  )
}

export { CircularLoader as Loader }
