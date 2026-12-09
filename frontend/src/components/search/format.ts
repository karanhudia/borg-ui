/** A count that stopped at its cap reads as a floor: "500+". */
export function formatCount(count: number, capped: boolean): string {
  return capped ? `${count}+` : String(count)
}

/** The analytics bucket for a search's result count; never the query. */
export function resultBucket(count: number): '0' | '1-10' | '11-100' | '100+' {
  if (count === 0) return '0'
  if (count <= 10) return '1-10'
  if (count <= 100) return '11-100'
  return '100+'
}
