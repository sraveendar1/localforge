import { useEffect, useRef } from "react";

// The intro's title art: green "digital rain" falling behind the LocalForge wordmark, and a hammer
// forging a glowing bar on an anvil, throwing sparks on every strike (the title flares with it).
// Original artwork in the app's own Matrix style. Everything stands still when the system asks for
// reduced motion, and the rain pauses when the window is hidden.

const GLYPHS = "ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜ0123456789ABCDEF<>/{}[]=+*";

function reducedMotion(): boolean {
  return typeof window !== "undefined" && !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
}

function MatrixRain() {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    const size = 14;
    let drops: number[] = [];
    const fit = () => {
      const { width, height } = canvas.getBoundingClientRect();
      canvas.width = Math.max(1, Math.floor(width));
      canvas.height = Math.max(1, Math.floor(height));
      drops = Array.from({ length: Math.ceil(canvas.width / size) }, () => Math.random() * -40);
      ctx.fillStyle = "#000";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    };
    fit();
    const still = reducedMotion();
    const draw = () => {
      ctx.fillStyle = "rgba(0, 0, 0, 0.08)";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.font = `${size}px monospace`;
      drops.forEach((y, i) => {
        const ch = GLYPHS[Math.floor(Math.random() * GLYPHS.length)];
        ctx.fillStyle = Math.random() > 0.96 ? "#c8ffd8" : "#16a34a";
        ctx.fillText(ch, i * size, y * size);
        drops[i] = y * size > canvas.height && Math.random() > 0.975 ? 0 : y + 1;
      });
    };
    if (still) {
      for (let k = 0; k < 60; k++) draw();
      return;
    }
    let raf = 0;
    let last = 0;
    const loop = (t: number) => {
      raf = requestAnimationFrame(loop);
      if (document.hidden || t - last < 55) return;
      last = t;
      draw();
    };
    raf = requestAnimationFrame(loop);
    window.addEventListener("resize", fit);
    return () => { cancelAnimationFrame(raf); window.removeEventListener("resize", fit); };
  }, []);
  return <canvas ref={ref} aria-hidden className="absolute inset-0 h-full w-full opacity-40" data-testid="matrix-rain" />;
}

function Anvil() {
  // The hammer swings on a 1.6s beat; sparks and the hot bar's glow fire on the strike (~42%).
  const sparks = [-70, -40, -15, 15, 40, 70, -55, 55];
  return (
    <svg viewBox="0 0 220 150" className="forge-anvil h-36 w-52" aria-hidden data-testid="forge-anvil">
      <defs>
        <radialGradient id="hot" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="#ffffff" />
          <stop offset="45%" stopColor="#7dffa8" />
          <stop offset="100%" stopColor="#16a34a" />
        </radialGradient>
      </defs>
      {/* anvil */}
      <path d="M40 96 H180 L168 108 H138 L132 126 H150 V136 H70 V126 H88 L82 108 H52 Z" fill="#06210f" stroke="#22c55e" strokeWidth="1.5" />
      <path d="M180 96 Q200 96 206 90 L180 90 Z" fill="#06210f" stroke="#22c55e" strokeWidth="1.5" />
      {/* the glowing bar being forged */}
      <rect className="forge-bar" x="82" y="88" width="64" height="8" rx="2" fill="url(#hot)" />
      {/* sparks */}
      <g className="forge-sparks">
        {sparks.map((dx, i) => (
          <circle key={i} className="forge-spark" cx="114" cy="88" r={i % 3 === 0 ? 1.8 : 1.2} fill="#c8ffd8"
            style={{ ["--dx" as string]: `${dx}px`, ["--dy" as string]: `${-28 - (i % 4) * 9}px`, animationDelay: `${(i % 3) * 0.02}s` }} />
        ))}
      </g>
      {/* hammer: pivots at the handle's end */}
      <g className="forge-hammer">
        <rect x="112" y="18" width="6" height="58" rx="2" fill="#0b3d1b" stroke="#22c55e" strokeWidth="1.2" />
        <rect x="96" y="66" width="38" height="16" rx="2" fill="#06210f" stroke="#4ade80" strokeWidth="1.5" />
      </g>
    </svg>
  );
}

export function ForgeHero() {
  return (
    <div className="relative overflow-hidden rounded-sm border border-mx-dim" data-testid="forge-hero">
      <MatrixRain />
      <div className="relative flex flex-col items-center gap-1 px-6 pb-6 pt-8 text-center">
        <Anvil />
        <h1 className="forge-title text-3xl font-semibold uppercase tracking-[0.35em] text-mx-bright glow">LocalForge</h1>
        <p className="mt-1 text-[11px] uppercase tracking-[0.3em] text-mx-green">plan · forge · approve</p>
      </div>
      <style>{`
        .forge-hammer { transform-origin: 115px 20px; transform-box: view-box; animation: forge-swing 1.6s cubic-bezier(.6,0,.4,1) infinite; }
        @keyframes forge-swing {
          0%   { transform: rotate(-38deg); }
          36%  { transform: rotate(-42deg); }
          42%  { transform: rotate(0deg); }
          48%  { transform: rotate(-6deg); }
          100% { transform: rotate(-38deg); }
        }
        .forge-bar { animation: forge-heat 1.6s linear infinite; }
        @keyframes forge-heat { 0%, 38% { opacity: .55; } 43% { opacity: 1; filter: drop-shadow(0 0 6px #7dffa8); } 70%, 100% { opacity: .55; } }
        .forge-spark { opacity: 0; animation: forge-spark 1.6s ease-out infinite; }
        @keyframes forge-spark {
          0%, 41% { opacity: 0; transform: translate(0, 0); }
          43% { opacity: 1; transform: translate(0, 0); }
          70% { opacity: 0; transform: translate(var(--dx), var(--dy)); }
          100% { opacity: 0; transform: translate(var(--dx), var(--dy)); }
        }
        .forge-title { animation: forge-flare 1.6s linear infinite; }
        @keyframes forge-flare { 0%, 41% { text-shadow: 0 0 6px rgba(34,197,94,.5); } 44% { text-shadow: 0 0 18px #7dffa8, 0 0 34px #22c55e; } 65%, 100% { text-shadow: 0 0 6px rgba(34,197,94,.5); } }
        @media (prefers-reduced-motion: reduce) {
          .forge-hammer, .forge-bar, .forge-spark, .forge-title { animation: none; }
          .forge-hammer { transform: rotate(-10deg); }
          .forge-spark { opacity: 0; }
        }
      `}</style>
    </div>
  );
}
