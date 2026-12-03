import './seasonal.css';

export function SeasonalGhost() {
  return <svg className="seasonal-ghost" viewBox="0 0 40 40" aria-hidden="true">
    <path fill="#e8d3b8" stroke="#93755d" strokeWidth="1.5" d="M7 31V19a13 13 0 0 1 26 0v12q-3 5-7 0-3 5-6 0-3 5-6 0-4 5-7 0Z" />
    <circle cx="15.5" cy="19" r="1.8" fill="#513827" /><circle cx="24.5" cy="19" r="1.8" fill="#513827" />
    <path d="M18 23q2 3 4 0" fill="none" stroke="#513827" strokeLinecap="round" />
  </svg>;
}

export function SeasonalHero() {
  const web = 'M1 1h110M1 1v110M1 1l96 44M1 1l77 77M1 1l44 96M27 1q-6 8-3 11-8 0-10 3-3 6-2 9-7-1-11 3M53 1q-9 12-6 20-12 0-15 10-10 4-11 16-11-3-20 6M83 1q-12 18-7 34-20 0-25 16-16 5-16 25-16-5-34 7';
  const bat = 'M1 8q7-8 15-3l3-3 1 4 2-4 3 3q8-5 14 3-9-2-12 8-4-5-7-5-3 0-7 5Q10 6 1 8Z';
  return <div className="kiroween-hero-details" aria-hidden="true">
    <svg className="kiroween-web kiroween-web-left" viewBox="0 0 112 112"><path d={web} /></svg>
    <svg className="kiroween-web kiroween-web-right" viewBox="0 0 112 112"><path d={web} /></svg>
    <svg className="kiroween-night" viewBox="0 0 130 90">
      <path fill="#d8b487" d="M96 6a18 18 0 1 0 19 24A17 17 0 0 1 96 6Z" />
      <g fill="#d5a17e"><path d={bat} transform="translate(8 35) rotate(-12 20 8)" /><path d={bat} transform="translate(48 56) scale(.72)" /><path d={bat} transform="translate(114 53) scale(.38)" /></g>
    </svg>
  </div>;
}
