/**
 * How long a song the lyrics will make, in seconds.
 *
 * The same model as the backend's `songforge/lyrics.py` (`estimate_seconds`),
 * for pages that show a length while typing without asking the server. Keep
 * the two in step: the constants and their source are documented there, and
 * the renders they were fitted to are in `tests/test_length_model.py`.
 */

const SECONDS_PER_ROOT_CHARACTER = 2.3;
const SECONDS_PER_ROOT_SECTION = 61;
const SECONDS_OFFSET = -65;
const MIN_SECONDS = 30;
const LINES_PER_SECTION = 4;
const WIDE_CHARACTER_WEIGHT = 3;

const SECTION_TAG = /\[[^\]]*\]/g;
/** Kana, CJK ideographs and Hangul: one character is a whole syllable. */
const WIDE_CHARACTER = /[぀-ヿ㐀-鿿가-힯]/g;

/** YuE2 decides the real length; most renders land within this share of the estimate. */
export const ESTIMATE_SPREAD = 0.25;

export function countSections(lyrics: string): number {
  const tags = lyrics.match(SECTION_TAG)?.length ?? 0;
  if (tags > 0) {
    const opening = lyrics.slice(0, lyrics.search(/\[[^\]]*\]/)).trim();
    return tags + (opening ? 1 : 0);
  }
  const verses = lyrics.split(/\n\s*\n/).filter((block) => block.trim());
  if (verses.length > 1) return verses.length;
  const lines = lyrics.split("\n").filter((line) => line.trim()).length;
  return Math.ceil(lines / LINES_PER_SECTION);
}

export function countCharacters(lyrics: string): number {
  const text = lyrics.replace(SECTION_TAG, "").trim();
  // Counted in code points, as Python does.
  const length = Array.from(text).length;
  const wide = text.match(WIDE_CHARACTER)?.length ?? 0;
  return length + (WIDE_CHARACTER_WEIGHT - 1) * wide;
}

export function estimateSeconds(lyrics: string): number {
  const sections = countSections(lyrics);
  const characters = countCharacters(lyrics);
  if (sections <= 0 && characters <= 0) return 0;
  const seconds =
    SECONDS_PER_ROOT_CHARACTER * Math.sqrt(characters) +
    SECONDS_PER_ROOT_SECTION * Math.sqrt(Math.max(1, sections)) +
    SECONDS_OFFSET;
  return Math.max(MIN_SECONDS, seconds);
}
