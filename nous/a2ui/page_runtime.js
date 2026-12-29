// F130: the first script of every page card. It closes the ways out that no response header closes: WebRTC, early
// connections (<link rel=preconnect>, dns-prefetch) and child frames, whose fresh window has WebRTC again.
// HTML made from text (innerHTML and the like) passes the Trusted Types policy below, which the browser enforces: the
// page's header allows this one policy only. Elements made by name pass the patched functions.
(() => {
  'use strict';
  // The page may replace any built-in function later. So everything used after this script ends is taken now, and each
  // expression has its own exec, which test() would otherwise look up in the shared prototype.
  const { apply } = Reflect;
  const own = (expression) => Object.freeze(Object.defineProperty(expression, 'exec', { value: RegExp.prototype.exec }));
  const NAMES = own(/^(?:[^:]*:)?(?:link|iframe|frame|frameset|fencedframe|portal|object|embed|applet|meta|base)$/i);
  // An entity of an XML document can hold any element in letters that are read only later.
  const TAGS = own(/<!ENTITY|<\/?(?:[^\s<>\/:]*:)?(?:link|iframe|frame|frameset|fencedframe|portal|object|embed|applet|meta|base)(?![a-z0-9_-])/i);
  const BLOB = own(/^blob:/);
  const test = Function.prototype.call.bind(RegExp.prototype.test);
  const text = String;
  const refuse = (what) => { throw new TypeError(`A page card cannot use ${what}.`); };
  const html = (value) => (test(TAGS, value) ? refuse('links, frames, meta or base elements') : value);

  // Without browser enforcement the page must never start, including on older engines.
  if (!globalThis.trustedTypes) return;
  trustedTypes.createPolicy('default', {
    createHTML: html,
    createScriptURL: (url) => (test(BLOB, url) ? url : refuse('scripts from an address')),
    createScript: () => refuse('scripts made from text'),
  });

  const fix = (object, name, value) => Object.defineProperty(object, name, { value, writable: false, configurable: false });
  for (const name of Object.getOwnPropertyNames(window)) {
    if (/^(?:webkit|moz)?RTC|^WebTransport|^XSLTProcessor$/.test(name)) fix(window, name, undefined);
  }

  // An element name is read once: an object could give another name on the second reading.
  const byName = (prototype, name, at) => {
    const original = prototype[name];
    if (!original) return;
    fix(prototype, name, function (...args) {
      if (name === 'createDocument' && args[at] == null) return apply(original, this, args);
      args[at] = text(args[at]);
      if (test(NAMES, args[at])) refuse(`<${args[at]}>`);
      return apply(original, this, args);
    });
  };
  byName(Document.prototype, 'createElement', 0);
  byName(Document.prototype, 'createElementNS', 1);
  byName(DOMImplementation.prototype, 'createDocument', 1);
  // Streaming HTML can split a single tag over multiple calls. Never validate the chunks separately.
  for (const name of ['write', 'writeln']) fix(Document.prototype, name, () => refuse('document.write'));

  // `class X extends HTMLLinkElement` makes such an element without a name.
  const define = CustomElementRegistry.prototype.define;
  fix(CustomElementRegistry.prototype, 'define', function (name, constructor, options) {
    if (options && options.extends !== undefined) refuse('customised built-in elements');
    return apply(define, this, [name, constructor]);
  });

  // The sanitising functions take plain text without asking the policy.
  for (const [object, name] of [[Element.prototype, 'setHTML'], [ShadowRoot.prototype, 'setHTML'], [Document, 'parseHTML']]) {
    const original = object[name];
    if (original) fix(object, name, function (...args) {
      args[0] = html(text(args[0]));
      return apply(original, this, args);
    });
  }
  // Last operation. A partially installed policy must leave every page script disabled.
  fix(globalThis, '__nousPageReady', true);
})();
