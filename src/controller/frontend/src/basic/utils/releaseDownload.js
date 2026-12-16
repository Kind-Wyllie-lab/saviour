// Download a release package from the release site, part by part
// (src/controller/release_site.py cuts it), with progress and a retry per
// part. Returns a File ready for the controller's chunked upload; the
// controller checks its SHA-256 against the published one before staging
// (the browser can't: crypto.subtle needs HTTPS, and rigs are served over
// plain HTTP).

const RETRIES = 3;

async function fetchPart(url, expectSize, onBytes, signal) {
  let lastErr;
  for (let attempt = 0; attempt < RETRIES; attempt++) {
    let got = 0;
    try {
      const r = await fetch(url, { cache: "no-store", signal });
      if (!r.ok) throw new Error(`${r.status} for ${url.split("/").pop()}`);
      const reader = r.body.getReader();
      const chunks = [];
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        got += value.length;
        onBytes(value.length);
      }
      if (expectSize != null && got !== expectSize) {
        throw new Error(`${url.split("/").pop()}: ${got} bytes, expected ${expectSize}`);
      }
      return new Blob(chunks);
    } catch (e) {
      onBytes(-got); // undo this attempt's progress
      if (signal?.aborted) throw e;
      lastErr = e;
    }
  }
  throw lastErr;
}

/** release = latest.json / release.json; baseUrl = the releases/ folder. */
export async function downloadRelease(baseUrl, release, { onProgress, signal } = {}) {
  const root = baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`;
  // release.base is "releases/<tag>/", relative to the site; baseUrl is the
  // site's releases/ folder, so resolve the part folder against its parent.
  const site = new URL("../", root);
  const partBase = new URL(release.base, site);
  let done = 0;
  const total = release.size;
  const blobs = [];
  for (const part of release.parts) {
    blobs.push(await fetchPart(new URL(part.file, partBase).toString(), part.size, (n) => {
      done += n;
      onProgress?.({ done, total });
    }, signal));
  }
  return new File(blobs, release.filename, { type: "application/zip" });
}
