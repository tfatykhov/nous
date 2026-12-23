// Pictures and videos from other addresses are shown after a click: only
// Nous's own address loads by itself. This names the host of any other
// address so a view can ask first (RemoteGate.svelte).
//
// Decisions:
//   - Relative and root-relative addresses resolve against the page, as the
//     browser will, so they are Nous's own. `//host/x` and `\\host\x` resolve
//     to host and are foreign.
//   - data: and blob: carry the bytes or point inside this page; nothing is
//     requested from a server, so they load at once.
//   - Only an address that parses and is http(s) on another origin is foreign.
//     Nous's own files (the static ones and the asset overlay) do not
//     redirect, so where an own address leads is not looked at.

/** The host a browser would contact for `raw`, or null when it is Nous's own or sends no request. */
export function foreignHost(raw: string): string | null {
  let url: URL;
  try {
    url = new URL(raw, location.href);
  } catch {
    return null; // unparseable: the browser loads nothing either
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
  return url.origin === location.origin ? null : url.hostname;
}
