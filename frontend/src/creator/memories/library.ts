import family from './family.svg';
import pets from './pets.svg';
import petsCat from './pets-window-cat.svg';
import coastalSunset from './travel-coast.svg';
import friendsBirthday from './friends-birthday.svg';
import everyday from './everyday.svg';

export { coastalSunset };

type Illustration = { art: string; alt: string };
const illustration = (art: string, alt: string): Illustration => ({ art, alt });

export const memories = [
  { label: 'Family', line: 'The people who feel like home.', tone: '#947453', opening: family, variants: [
    illustration(family, 'A parent and child sharing a quiet moment by a window'),
  ] },
  { label: 'Pets', line: 'A little life that changed yours.', tone: '#938261', opening: pets, variants: [
    illustration(pets, 'A sleeping dog curled up on a rug'),
    illustration(petsCat, 'A cat resting beside a window'),
  ] },
  { label: 'Travel', line: 'Somewhere you left a piece of yourself.', tone: '#78816d', opening: coastalSunset, variants: [
    illustration(coastalSunset, 'Two lounge chairs and a coconut drink on a quiet beach at sunset'),
  ] },
  { label: 'Friends', line: 'The nights that felt endless.', tone: '#966c57', opening: friendsBirthday, variants: [
    illustration(friendsBirthday, 'Five friends in party hats celebrating around a birthday cake with lit candles'),
  ] },
  { label: 'Everyday', line: 'Nothing special. Everything meaningful.', tone: '#a48e69', opening: everyday, variants: [
    illustration(everyday, 'Coffee and a notebook in late afternoon light'),
  ] },
] as const;

export const memoryGallery = memories.flatMap(({ variants }) => variants);
const variantCount = Math.max(...memories.map(({ variants }) => variants.length));
export const decorativeMemories = Array.from({ length: variantCount }, (_, index) => index).flatMap(index =>
  memories.flatMap(({ variants }) => variants[index] ? [variants[index].art] : []));
