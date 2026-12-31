// Small illustrations for the three entry points. The visible link text is the accessible name.
export function TaskArt({ type }: { type: "skill" | "prompt" | "agent" }) {
  return (
    <svg
      viewBox="0 0 110 92"
      className="task-art"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinejoin="round"
      strokeLinecap="round"
      aria-hidden="true"
    >
      <defs>
        <pattern id={type + "-dots"} width="7" height="7" patternUnits="userSpaceOnUse">
          <circle cx="2" cy="2" r=".88" fill="currentColor" stroke="none" />
        </pattern>
      </defs>
      <rect
        x="10"
        y="15"
        width="93"
        height="66"
        fill={"url(#" + type + "-dots)"}
        opacity=".23"
        stroke="none"
      />
      {type === "skill" ? (
        <>
          <path d="m18 54 39-21 38 21v6L57 81 18 60z" fill="var(--art-mid)" />
          <path d="m18 54 39-21 38 21-38 21z" fill="var(--art-fill)" />
          <path d="m18 41 39-21 38 21v6L57 68 18 47z" fill="var(--art-mid)" />
          <path d="m18 41 39-21 38 21-38 21z" fill="var(--art-fill)" />
          <path d="m18 28 39-21 38 21v6L57 55 18 34z" fill="var(--art-mid)" />
          <path d="m18 28 39-21 38 21-38 21z" fill="var(--art-paper)" />
          <path d="m46 22-10 6 10 6m21-12 10 6-10 6m-6-14-9 16" strokeWidth="2.6" />
        </>
      ) : type === "prompt" ? (
        <>
          <g transform="rotate(-10 54 45)">
            <rect x="24" y="16" width="49" height="61" rx="5" fill="var(--art-mid)" />
            <rect x="31" y="10" width="49" height="61" rx="5" fill="var(--art-paper)" />
            <path d="M40 22h23M40 31h30M40 39h30M40 47h19M40 55h13" />
            <path d="M40 22h16" strokeWidth="3.5" />
          </g>
          <circle cx="74" cy="60" r="17" fill="var(--art-fill)" />
          <path d="m66 60 6 6 10-12" strokeWidth="3" />
        </>
      ) : (
        <>
          <path d="M29 40V26h49v18M54 45v21H26V47m28 19h28V47" strokeDasharray="4 4" />
          <path d="m54 8 17 10v20L54 48 37 38V18z" fill="var(--art-paper)" />
          <path d="m37 18 17 10 17-10M54 28v20l17-10V18" fill="var(--art-mid)" />
          <path d="m37 18 17 10 17-10-17-10z" fill="var(--art-fill)" />
          <rect x="13" y="35" width="25" height="23" rx="6" fill="var(--art-fill)" />
          <path d="M20 43h11m-11 6h6" />
          <rect x="70" y="35" width="25" height="23" rx="6" fill="var(--art-paper)" />
          <path d="m77 43 4 4-4 4m7 0h4" />
          <circle cx="54" cy="66" r="11" fill="var(--art-mid)" />
          <path d="m49 66 4 4 6-8" strokeWidth="2.4" />
        </>
      )}
    </svg>
  );
}
