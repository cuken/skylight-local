/*
 * Inline SVG icons.
 *
 * No icon package and no icon font: the published page runs under a strict CSP
 * with no external hosts, and a dependency for twelve glyphs is not worth the
 * bytes or the supply chain.
 */
import type { SVGProps } from "react";

type Props = SVGProps<SVGSVGElement>;

function Svg({ children, ...rest }: Props & { children: React.ReactNode }) {
  return (
    <svg
      width="24"
      height="24"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...rest}
    >
      {children}
    </svg>
  );
}

export const CalendarIcon = (p: Props) => (
  <Svg {...p}>
    <rect x="3" y="5" width="18" height="16" rx="3" />
    <path d="M3 10h18M8 3v4M16 3v4" />
  </Svg>
);

export const CheckIcon = (p: Props) => (
  <Svg {...p}><path d="M4 12.5 9.5 18 20 6.5" /></Svg>
);

export const StarIcon = (p: Props) => (
  <Svg {...p}>
    <path d="m12 3.6 2.6 5.3 5.8.85-4.2 4.1 1 5.75L12 16.9l-5.2 2.7 1-5.75-4.2-4.1 5.8-.85Z" />
  </Svg>
);

export const SparkIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M12 3.5l1.9 4.6L18.5 10l-4.6 1.9L12 16.5l-1.9-4.6L5.5 10l4.6-1.9L12 3.5z" />
    <path d="M18 16.5l.8 1.9 1.9.8-1.9.8-.8 1.9-.8-1.9-1.9-.8 1.9-.8.8-1.9z" />
  </Svg>
);

export const ListIcon = (p: Props) => (
  <Svg {...p}>
    <rect x="4" y="3.5" width="16" height="17" rx="3" />
    <path d="M8.5 9h7M8.5 13h7M8.5 17h4" />
  </Svg>
);

export const MealsIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M7 3v8a2 2 0 0 0 4 0V3M9 11v10M17 3c-1.5 1.5-2 3.2-2 5.5 0 1.6.7 2.5 2 2.5v10" />
  </Svg>
);

export const RecipesIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H12v18H6.5A2.5 2.5 0 0 1 4 18.5Z" />
    <path d="M20 5.5A2.5 2.5 0 0 0 17.5 3H12v18h5.5a2.5 2.5 0 0 0 2.5-2.5Z" />
  </Svg>
);

export const PhotosIcon = (p: Props) => (
  <Svg {...p}>
    <rect x="3" y="4.5" width="18" height="15" rx="3" />
    <circle cx="8.5" cy="10" r="1.6" />
    <path d="m4 17 5-4.5 4.5 4L17 13l3 3" />
  </Svg>
);

export const ProfilesIcon = (p: Props) => (
  <Svg {...p}>
    <circle cx="9" cy="8.5" r="3.3" />
    <path d="M2.8 20a6.4 6.4 0 0 1 12.4 0" />
    <path d="M16.2 6.2a3.3 3.3 0 0 1 0 6.1M17.5 14.4A6.4 6.4 0 0 1 21.4 20" />
  </Svg>
);

export const ChevronLeft = (p: Props) => (
  <Svg {...p}><path d="M15 5 8 12l7 7" /></Svg>
);
export const ChevronRight = (p: Props) => (
  <Svg {...p}><path d="m9 5 7 7-7 7" /></Svg>
);
export const ChevronDown = (p: Props) => (
  <Svg {...p} width="18" height="18"><path d="m5 9 7 7 7-7" /></Svg>
);

export const TodayIcon = (p: Props) => (
  <Svg {...p}>
    <rect x="3" y="5" width="18" height="16" rx="3" />
    <path d="M3 10h18" />
    <circle cx="12" cy="15" r="2" fill="currentColor" stroke="none" />
  </Svg>
);

export const FilterIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" />
    <circle cx="12" cy="12" r="2.8" />
    <path d="m4 20 16-16" />
  </Svg>
);

export const SearchIcon = (p: Props) => (
  <Svg {...p}><circle cx="11" cy="11" r="6.5" /><path d="m16 16 4.5 4.5" /></Svg>
);

export const PlusIcon = (p: Props) => (
  <Svg {...p} strokeWidth="2"><path d="M12 5v14M5 12h14" /></Svg>
);

/** A chain link — "bring this in from a URL". */
export const LinkIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M10.5 13.5a4 4 0 0 0 5.7 0l2.3-2.3a4 4 0 1 0-5.7-5.7l-1.2 1.2" />
    <path d="M13.5 10.5a4 4 0 0 0-5.7 0l-2.3 2.3a4 4 0 1 0 5.7 5.7l1.2-1.2" />
  </Svg>
);

export const TrashIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M4 7h16M9.5 7V4.8h5V7M6.5 7l.9 12.2a2 2 0 0 0 2 1.8h5.2a2 2 0 0 0 2-1.8L17.5 7" />
  </Svg>
);

/** A door with an arrow leaving it. Sign out shared `SettingsIcon` until the
 *  menu gained a real Settings entry, at which point two identical glyphs in
 *  one menu stopped being harmless. */
export const SignOutIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3" />
    <path d="M10 8l-4 4 4 4M6 12h9" />
  </Svg>
);

export const SettingsIcon = (p: Props) => (
  <Svg {...p}>
    <circle cx="10" cy="8" r="3.3" />
    <path d="M3.6 19a6.4 6.4 0 0 1 10.2-3.1" />
    <circle cx="17.5" cy="17.5" r="2.2" />
    <path d="M17.5 13.9v1M17.5 20.1v1M21.1 17.5h-1M14.9 17.5h-1" />
  </Svg>
);

export const PencilIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M4 20h4L19.2 8.8a2.4 2.4 0 0 0-3.4-3.4L4.6 16.6 4 20Z" />
    <path d="m14.5 6.8 3.2 3.2" />
  </Svg>
);

export const RepeatIcon = (p: Props) => (
  <Svg {...p}>
    <path d="M4 9.5A4.5 4.5 0 0 1 8.5 5H18M18 5l-3-3M18 5l-3 3" />
    <path d="M20 14.5A4.5 4.5 0 0 1 15.5 19H6M6 19l3 3M6 19l3-3" />
  </Svg>
);

export const MoreIcon = (p: Props) => (
  <Svg {...p} strokeWidth="2.4">
    <path d="M6 12h.01M12 12h.01M18 12h.01" />
  </Svg>
);


/*
 * Brand marks for the two hand-off buttons.
 *
 * Drawn rather than fetched: the CSP on this app forbids remote images, and
 * checking a retailer's trademarked artwork into the repo is not ours to do.
 * These are plain monograms in each brand's colour — enough to find the right
 * button at a glance, without passing themselves off as the real logo.
 */
export const HarrisTeeterMark = ({ size = 18 }: { size?: number }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true"
       focusable="false">
    <circle cx="12" cy="12" r="11" fill="#00953B" />
    <text x="12" y="16.4" textAnchor="middle" fill="#fff"
          fontSize="10.5" fontWeight="700" fontFamily="system-ui, sans-serif">
      HT
    </text>
  </svg>
);

export const AmazonMark = ({ size = 18 }: { size?: number }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true"
       focusable="false">
    <circle cx="12" cy="12" r="11" fill="#232F3E" />
    <text x="12" y="16.4" textAnchor="middle" fill="#FF9900"
          fontSize="11" fontWeight="700" fontFamily="system-ui, sans-serif">
      a
    </text>
  </svg>
);
