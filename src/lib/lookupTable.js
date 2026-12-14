export function lookupTable(entries) {
  return Object.freeze(Object.assign(Object.create(null), entries));
}
