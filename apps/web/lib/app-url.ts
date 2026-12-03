// The address users open in their browser. request.url can't be used for this:
// behind `next start --hostname 0.0.0.0` it reports the bind address.
export function appUrl(path: string): URL {
  return new URL(path, process.env.APP_URL?.trim() || "http://localhost:3000");
}
