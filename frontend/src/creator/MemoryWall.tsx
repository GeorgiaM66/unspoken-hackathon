import { useEffect, useState, type CSSProperties } from 'react';
import { decorativeMemories } from './memories/library';

const wallRows = 12;

export function MemoryWall({ editing }: { editing: boolean }) {
  const [hidden, setHidden] = useState(() => document.hidden);
  useEffect(() => {
    const onVisibility = () => setHidden(document.hidden);
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, []);

  return <div className="studio-memory-wall" aria-hidden="true" data-paused={editing || hidden}>
    {(['left', 'right'] as const).map(side => <div className={`studio-memory-gutter studio-memory-gutter--${side}`} key={side}>
      <div className="studio-memory-track" style={{ '--wall-rows': wallRows } as CSSProperties}>
        {[0, 1].map(copy => <div className="studio-memory-group" key={copy}>
          {Array.from({ length: wallRows }, (_, index) => {
            const offset = side === 'left' ? 0 : Math.floor(decorativeMemories.length / 2);
            const image = decorativeMemories[(index + offset) % decorativeMemories.length];
            return <img key={index} src={image} alt="" decoding="async" />;
          })}
        </div>)}
      </div>
    </div>)}
  </div>;
}
