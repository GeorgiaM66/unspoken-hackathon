import { coastalSunset as sampleIllustration } from './memories/library';

export const sampleVideo = '/__local-sample/paris-v4.mp4';
export const photo = (name: string) => import.meta.env.DEV
  ? import.meta.env.BASE_URL + 'outputs/creator-media/' + name + '.jpg'
  : sampleIllustration;
// Verified against the V4 typography confirmation's bound production partition.
export const frameRate = 30;
export const cuts = [0, 42, 64, 85, 106, 159, 181, 203, 224, 245, 267, 288, 310, 331, 352, 374, 395, 417] as const;

export const media = [
  { id: 'opening', title: 'At the museum', kind: 'Photo' },
  { id: 'second', title: 'Lunch stop', kind: 'Photo' },
  { id: 'third', title: 'On the way', kind: 'Photo' },
  { id: 'fourth', title: 'Street details', kind: 'Photo' },
  { id: 'hold', title: 'Looking out', kind: 'Photo' },
  { id: 'turn', title: 'Under the glass roof', kind: 'Photo' },
  { id: 'street', title: 'Through the city', kind: 'Photo' },
  { id: 'river', title: 'The glass dome', kind: 'Photo' },
  { id: 'finale', title: 'One last look', kind: 'Photo' },
] as const;

const names = ['At the museum', 'Lunch stop', 'On the way', 'Street details', 'Looking out',
  'In transit', 'An open window', 'Under the glass roof', 'Across town', 'Through the city',
  'On the avenue', 'Into the light', 'The glass dome', 'A closer look', 'City textures',
  'The last moments', 'One last look'];
export const scenes = names.map((title, index) => ({
  title, start: cuts[index], end: cuts[index + 1],
}));

export function timecode(frame: number): string {
  const millis = Math.round(frame * 1000 / frameRate);
  return `0:${String(Math.floor(millis / 1000)).padStart(2, '0')}.${String(millis % 1000).padStart(3, '0')}`;
}
