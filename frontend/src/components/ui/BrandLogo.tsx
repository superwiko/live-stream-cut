import { cn } from "@/lib/format";

export interface BrandLogoProps {
  className?: string;
}

/**
 * Option B — Swiss Flat Minimalist LiveCut mark:
 * - Crisp flat off-white (#FAFAFA) rounded square with subtle #E4E4E7 hairline border
 * - Bold obsidian-black (#111111) rounded film frame sliced diagonally at the lower-right
 * - Flat vermilion-red (#F43F5E) live recording dot in the upper-right
 */
export function BrandLogo({ className }: BrandLogoProps) {
  return (
    <svg
      viewBox="0 0 64 64"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      aria-hidden="true"
      className={cn("shrink-0", className)}
    >
      {/* Flat off-white rounded square with subtle hairline border */}
      <rect
        x="1"
        y="1"
        width="62"
        height="62"
        rx="14"
        fill="#FAFAFA"
        stroke="#E4E4E7"
        strokeWidth="1.5"
      />
      {/* Bold flat obsidian-black rounded film frame */}
      <rect
        x="13"
        y="14.5"
        width="38"
        height="35"
        rx="5.6"
        stroke="#111111"
        strokeWidth="5.2"
      />
      {/* 45-degree diagonal cut slicing the lower-right corner cleanly */}
      <line
        x1="36"
        y1="54.4"
        x2="56"
        y2="34.4"
        stroke="#FAFAFA"
        strokeWidth="4.2"
        strokeLinecap="butt"
      />
      {/* Flat vermilion-red live recording dot */}
      <circle cx="40" cy="25.6" r="3.8" fill="#F43F5E" />
    </svg>
  );
}
