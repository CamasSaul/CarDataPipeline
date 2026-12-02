import { createHash } from 'crypto';

/**
 * Generate a content hash for deduplication.
 * The hash is based on the cleaned text content to identify duplicates.
 */
export function generateContentHash(data: { content?: string }): string {
  const hashSource = JSON.stringify({
    content: data.content?.toLowerCase().trim() || '',
  });
  return createHash('sha256').update(hashSource).digest('hex');
}

/**
 * Calculate text similarity ratio between two strings (0 to 1).
 * Equivalent to Python's difflib.SequenceMatcher.ratio().
 */
export function textSimilarity(a: string, b: string): number {
  if (!a.length || !b.length) {
    return 0;
  }

  const lenA = a.length;
  const lenB = b.length;

  // Longest Common Subsequence (LCS) based approach
  const dp: number[][] = Array.from({ length: lenA + 1 }, () =>
    new Array(lenB + 1).fill(0)
  );

  let maxLcs = 0;
  for (let i = 1; i <= lenA; i++) {
    for (let j = 1; j <= lenB; j++) {
      if (a[i - 1] === b[j - 1]) {
        dp[i][j] = dp[i - 1][j - 1] + 1;
        maxLcs = Math.max(maxLcs, dp[i][j]);
      }
    }
  }

  const total = lenA + lenB;
  return (2 * maxLcs) / total;
}

/**
 * Check if two strings are duplicates based on similarity threshold.
 */
export function isDuplicateText(textA: string, textB: string, threshold: number = 0.8): boolean {
  return textSimilarity(textA, textB) > threshold;
}
