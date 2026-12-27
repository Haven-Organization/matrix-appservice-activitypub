  // -- reading instances from the page itself ----------------------------------------
  //
  // Timelines, threads, account search and profiles, asked of the instance
  // being browsed straight from here instead of by the bridge, as the same
  // objects bridge.widget_browse answers with (_normalize_status and
  // _normalize_misskey_note there are the originals: keep the two alike).
  // Their HTML is an instance's word for what a stranger wrote: it is only
  // ever shown through setHtml.

  const MASTODON_LIKE = ["mastodon", "pleroma", "akkoma", "hometown", "glitch-soc", "gotosocial", "sharkey"];
  const MISSKEY_LIKE = ["misskey", "calckey", "firefish", "iceshrimp"];
  const DIRECT_PAGE = 20;
  const DIRECT_REPLIES = 15;
  const SOFTWARE_DAYS = 3;

  function isObject(v) { return !!v && typeof v === "object" && !Array.isArray(v); }
  function obj(v) { return isObject(v) ? v : {}; }
  function list(v) { return Array.isArray(v) ? v : []; }
  function strOr(v, other) { return typeof v === "string" ? v : other; }
  function isDomain(d) { return typeof d === "string" && /^[a-z0-9-]+(\.[a-z0-9-]+)+(:\d+)?$/i.test(d); }
  function escapeHtml(text) {
    return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
  }
  function hostOf(url) { try { return new URL(url).hostname; } catch (e) { return ""; } }

  // An error that isn't the instance's refusal: the bridge may do better.
  class DirectFailure extends Error {}
  class NeedsLogin extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }
  class InstanceRefused extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  // {token}: the user's sign-in there, kept in this browser.
  async function askInstance(domain, path, opts) {
    opts = opts || {};
    if (!isDomain(domain)) throw new DirectFailure("That isn't an instance.");
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), opts.timeout || 15000);
    const headers = {};
    if (opts.token) headers.Authorization = "Bearer " + opts.token;
    if (opts.json) headers["Content-Type"] = "application/json";
    try {
      const res = await fetch("https://" + domain + path, {
        method: opts.method || (opts.json || opts.form || opts.multipart ? "POST" : "GET"), headers: headers, signal: abort.signal, credentials: "omit", referrerPolicy: "no-referrer",
        body: opts.json ? JSON.stringify(opts.json) : opts.form ? new URLSearchParams(opts.form) : opts.multipart || undefined,
      });
      // Posting: the instance's own reason, as it says it.
      if (opts.acting && !res.ok) {
        let said = "";
        try { said = strOr(obj(await res.json()).error, ""); } catch (e) {}
        throw new InstanceRefused(said ? domain + ": " + said : domain + " answered " + res.status + ".", res.status);
      }
      if (res.status === 401 || res.status === 403 || res.status === 422) throw new NeedsLogin(domain + " needs you to be signed in.", res.status);
      if (!res.ok) throw new DirectFailure(domain + " answered " + res.status + ".");
      return await res.json();
    } catch (e) {
      if (e instanceof NeedsLogin || e instanceof DirectFailure || e instanceof InstanceRefused) throw e;
      throw new DirectFailure("Couldn't reach " + domain + ".");
    } finally { clearTimeout(timer); }
  }

  // Which kind of API an instance has: "mastodon", "misskey" or null.
  // fallback(domain): the bridge's answer, {software: name}, for one whose
  // NodeInfo can't be read from here.
  const SOFTWARE_KEY = "fediverse-bridge-software";
  async function familyOf(domain, fallback) {
    const kept = recall(SOFTWARE_KEY);
    let name = Array.isArray(kept[domain]) && Date.now() - kept[domain][1] < SOFTWARE_DAYS * 86400000 ? kept[domain][0] : null;
    if (!name) {
      try {
        const links = list((await askInstance(domain, "/.well-known/nodeinfo", { timeout: 8000 })).links);
        const last = links.slice().reverse().find((l) => isObject(l) && l.href);
        const href = new URL(last.href);
        if (href.protocol !== "https:" || href.host !== domain) throw new DirectFailure("elsewhere");
        name = String(obj((await askInstance(domain, href.pathname + href.search, { timeout: 8000 })).software).name || "").toLowerCase();
      } catch (e) {
        name = String((await fallback(domain)).software || "").toLowerCase();
      }
      if (name) { kept[domain] = [name, Date.now()]; remember(SOFTWARE_KEY, kept); }
    }
    return MASTODON_LIKE.includes(name) ? "mastodon" : MISSKEY_LIKE.includes(name) ? "misskey" : null;
  }

  function withEmoji(html, map) {
    if (!Object.keys(map).length) return html;
    return html.replace(/:([a-zA-Z0-9_+-]+):/g, (whole, code) => Object.prototype.hasOwnProperty.call(map, code) && map[code]
      ? '<img class="emoji" src="' + escapeHtml(map[code]) + '" alt=":' + code + ':" title=":' + code + ':">' : whole);
  }
  function mastodonEmoji(emojis) {
    const map = {};
    list(emojis).forEach((e) => {
      const url = obj(e).url || obj(e).static_url;
      if (typeof obj(e).shortcode === "string" && typeof url === "string") map[e.shortcode] = url;
    });
    return map;
  }
  function misskeyEmoji(of) {
    const map = {};
    Object.entries(obj(obj(of).emojis)).forEach(([k, v]) => { if (typeof v === "string") map[k] = v; });
    return map;
  }
  function nameHtml(name, map) { return withEmoji(escapeHtml(name), map); }
  function actorIdOf(account) { return account.uri || obj(account.pleroma).ap_id || null; }
  // user@instance: an instance gives its own accounts' acct without the domain.
  function fullAcct(account, domain) {
    const acct = account.acct || account.username || "";
    return !acct || acct.includes("@") ? acct : acct + "@" + domain;
  }

  function statusReactions(status) {
    return list(obj(obj(status).pleroma).emoji_reactions).filter(isObject)
      .map((r) => ({ name: r.name || "", count: r.count || 0, url: strOr(r.url, null) }));
  }

  // A Mastodon-API status. parent: the one it replies to, where known.
  function directStatus(status, domain, parent) {
    if (!isObject(status)) return null;
    const boosted = isObject(status.reblog), base = boosted ? status.reblog : status;
    if (typeof base.uri !== "string" || !base.uri) return null;
    const account = obj(base.account), name = account.display_name || account.username || "(unknown)";
    const booster = boosted && isObject(status.account) ? status.account : null;
    const boosterName = booster ? booster.display_name || booster.username || "" : "";
    const mention = obj(list(base.mentions)[0]);
    return {
      uri: base.uri, url: base.url || base.uri,
      local_id: strOr(base.id, null), local_domain: domain, created_at: base.created_at || null,
      content_html: withEmoji(strOr(base.content, ""), mastodonEmoji(base.emojis)),
      sensitive: !!base.sensitive, spoiler_text: strOr(base.spoiler_text, ""),
      author: {
        actor_id: actorIdOf(account), display_name: name, display_name_html: nameHtml(name, mastodonEmoji(account.emojis)),
        handle: fullAcct(account, domain), avatar_url: account.avatar || account.avatar_static || null, url: account.url || null,
        local: typeof account.id === "string" && !String(account.acct || "").includes("@") && actorIdOf(account) ? { id: account.id, domain: domain } : null,
      },
      media: list(base.media_attachments).filter((m) => isObject(m) && typeof m.url === "string").map((m) => {
        const kind = m.type === "gifv" ? "video" : m.type;
        return {
          type: kind, url: kind === "video" || kind === "audio" ? m.url : m.preview_url || m.url, full_url: m.url,
          description: strOr(m.description, ""),
        };
      }),
      counts: { replies: base.replies_count || 0, reblogs: base.reblogs_count || 0, favourites: base.favourites_count || 0 },
      reactions: statusReactions(base),
      in_reply_to: !!base.in_reply_to_id,
      reply_hint_display_name: parent ? obj(parent.account).display_name || null : null,
      reply_hint_display_name_html: parent && obj(parent.account).display_name ? nameHtml(obj(parent.account).display_name, mastodonEmoji(obj(parent.account).emojis)) : null,
      reply_hint_handle: typeof mention.acct === "string" ? "@" + mention.acct : null,
      boosted_by: booster ? {
        actor_id: actorIdOf(booster), display_name: boosterName, display_name_html: nameHtml(boosterName, mastodonEmoji(booster.emojis)),
        handle: fullAcct(booster, domain), avatar_url: booster.avatar || booster.avatar_static || null,
      } : null,
      instance: hostOf(base.url || base.uri) || domain,
      // As the signed-in user sees it: what they did to it already.
      viewer: typeof base.favourited === "boolean" ? { domain: domain, id: base.id, favourited: base.favourited, reblogged: !!base.reblogged } : null,
    };
  }

  function misskeyHtml(text, map) {
    if (!text) return "";
    const linked = escapeHtml(text).replace(/https?:\/\/\S+/g, (url) => '<a href="' + url + '" rel="nofollow noopener" target="_blank">' + url + "</a>");
    return withEmoji(linked.replace(/\n/g, "<br>"), map);
  }
  function misskeyHandle(user, domain) {
    const name = strOr(user.username, "");
    return name ? "@" + name + "@" + (typeof user.host === "string" && user.host ? user.host : domain) : "";
  }
  function misskeyActorId(user, domain) {
    return !user.host && typeof user.id === "string" && user.id ? "https://" + domain + "/users/" + user.id : null;
  }
  function directNote(note, domain) {
    if (!isObject(note)) return null;
    const renoted = isObject(note.renote) && !String(note.text || "").trim(), base = renoted ? note.renote : note;
    if (typeof base.id !== "string" || !base.id) return null;
    const uri = "https://" + domain + "/notes/" + base.id, user = obj(base.user);
    const booster = renoted && isObject(note.user) ? note.user : null;
    const name = user.name || user.username || "(unknown)", boosterName = booster ? booster.name || booster.username || "" : "";
    const who = (u, n) => ({
      actor_id: misskeyActorId(u, domain), display_name: n, display_name_html: nameHtml(n, misskeyEmoji(u)),
      handle: misskeyHandle(u, domain), avatar_url: strOr(u.avatarUrl, null),
    });
    return {
      uri: uri, url: uri, created_at: base.createdAt || null,
      content_html: misskeyHtml(strOr(base.text, ""), misskeyEmoji(base)),
      sensitive: !!strOr(base.cw, ""), spoiler_text: strOr(base.cw, "") || "",
      author: Object.assign(who(user, name), { url: !user.host && typeof user.username === "string" && user.username ? "https://" + domain + "/@" + user.username : null }),
      media: list(base.files).filter((f) => isObject(f) && typeof f.url === "string").map((f) => {
        const mime = strOr(f.type, "");
        const kind = mime.startsWith("image/") ? "image" : mime.startsWith("video/") ? "video" : mime.startsWith("audio/") ? "audio" : null;
        return kind ? { type: kind, url: f.url, description: strOr(f.comment, "") } : null;
      }).filter(Boolean),
      counts: { replies: base.repliesCount || 0, reblogs: base.renoteCount || 0, favourites: base.reactionCount || 0 },
      reactions: Object.entries(obj(base.reactions)).filter(([, n]) => Number.isInteger(n) && n > 0)
        .map(([n, count]) => ({ name: n.replace(/^:+|:+$/g, ""), count: count, url: null })),
      in_reply_to: !!base.replyId, reply_hint_display_name: null, reply_hint_handle: null,
      boosted_by: booster ? who(booster, boosterName) : null,
      instance: domain,
    };
  }

  // Each is given the instance, and the user's sign-in there if any.
  const direct = {
    // local: true, false, or "home" for whom the signed-in account follows.
    async timeline(domain, family, local, maxId, token, timeout) {
      let raw, posts;
      const home = local === "home";
      if (family === "misskey") {
        const body = { limit: DIRECT_PAGE };
        if (token) body.i = token;
        if (maxId) body.untilId = maxId;
        raw = await askInstance(domain, home ? "/api/notes/timeline" : "/api/notes/" + (local ? "local" : "global") + "-timeline", { json: body, timeout: timeout });
        posts = list(raw).map((n) => directNote(n, domain));
      } else {
        const q = new URLSearchParams(Object.assign(home ? { limit: DIRECT_PAGE } : { local: local ? "true" : "false", limit: DIRECT_PAGE }, maxId ? { max_id: maxId } : {}));
        raw = await askInstance(domain, (home ? "/api/v1/timelines/home?" : "/api/v1/timelines/public?") + q, { token: token, timeout: timeout });
        posts = list(raw).map((s) => directStatus(s, domain));
      }
      if (!Array.isArray(raw)) throw new DirectFailure(domain + " answered something else.");
      const last = raw.length >= DIRECT_PAGE ? obj(raw[raw.length - 1]).id : null;
      return { posts: posts.filter(Boolean), next: last === null || last === undefined ? "" : String(last) };
    },
    // The thread as this instance has it. missing: whether it counts more
    // replies than it shows.
    async thread(domain, id, token) {
      const path = "/api/v1/statuses/" + encodeURIComponent(id);
      const [status, context] = await Promise.all([askInstance(domain, path, { token: token }), askInstance(domain, path + "/context", { token: token })]);
      const post = directStatus(status, domain);
      if (!post) throw new DirectFailure("Couldn't load that post.");
      const below = list(context.descendants).filter(isObject);
      const answers = below.filter((s) => s.in_reply_to_id === status.id);
      const replies = answers.slice(0, DIRECT_REPLIES).map((s) => {
        const reply = directStatus(s, domain, status);
        if (!reply) return null;
        const answer = below.find((b) => b.in_reply_to_id === s.id && obj(b.account).id === obj(status.account).id);
        reply.op_reply = answer ? directStatus(answer, domain, s) : null;
        return reply;
      }).filter(Boolean);
      return {
        ancestors: list(context.ancestors).map((s) => directStatus(s, domain)).filter(Boolean), post: post, replies: replies,
        missing: answers.length < (status.replies_count || 0),
      };
    },
    async search(domain, family, q, token) {
      if (family === "misskey") {
        const users = await askInstance(domain, "/api/users/search-by-username-and-host", { json: { username: q, limit: 8 } });
        return list(users).filter(isObject).map((u) => {
          const name = u.name || u.username || "";
          return { actor_id: misskeyActorId(u, domain), handle: misskeyHandle(u, domain), display_name: name, display_name_html: nameHtml(name, misskeyEmoji(u)), avatar_url: strOr(u.avatarUrl, null) };
        });
      }
      const found = await askInstance(domain, "/api/v2/search?" + new URLSearchParams({ q: q, type: "accounts", limit: 8, resolve: "false" }), { token: token });
      return list(found.accounts).filter(isObject).map((a) => {
        const acct = a.acct || a.username || "", name = a.display_name || a.username || acct;
        return {
          actor_id: a.uri || obj(a.pleroma).ap_id || a.url, handle: acct.includes("@") ? "@" + acct : "@" + acct + "@" + domain,
          display_name: name, display_name_html: nameHtml(name, mastodonEmoji(a.emojis)), avatar_url: a.avatar || a.avatar_static || null,
        };
      });
    },
    // An account of the instance's own.
    async profile(domain, id, token) {
      const a = await askInstance(domain, "/api/v1/accounts/" + encodeURIComponent(id), { token: token });
      const actorId = actorIdOf(a), map = mastodonEmoji(a.emojis), name = a.display_name || a.username;
      if (!actorId || hostOf(actorId) !== domain.replace(/:\d+$/, "") || typeof a.username !== "string") throw new DirectFailure("Couldn't load that profile.");
      return {
        actor_id: actorId, display_name: name, display_name_html: nameHtml(name, map), handle: "@" + a.username + "@" + domain,
        avatar_url: a.avatar || null, banner_url: a.header || null, bio_html: withEmoji(strOr(a.note, ""), map),
        url: a.url || actorId, has_posts: true, local: { id: id, domain: domain },
      };
    },
    async profilePosts(domain, id, maxId, token) {
      const raw = await askInstance(domain, "/api/v1/accounts/" + encodeURIComponent(id) + "/statuses?" +
        new URLSearchParams(Object.assign({ limit: DIRECT_PAGE }, maxId ? { max_id: maxId } : {})), { token: token });
      const last = obj(list(raw)[list(raw).length - 1]).id;
      return { posts: list(raw).map((s) => directStatus(s, domain)).filter(Boolean), next_cursor: list(raw).length >= DIRECT_PAGE && last ? String(last) : "" };
    },
  };

  // -- signing in from the page: the token never leaves this browser ------------------

  const TOKENS_KEY = "fediverse-bridge-sign-ins", APPS_KEY = "fediverse-bridge-apps";
  // What a sign-in that may post asks for: everything a client does.
  const POSTING_SCOPES = "read write";
  // Where an instance sends the user back to: the bridge, which hands the
  // code to the page. Without one, the instance shows the code to copy here.
  const NO_CALLBACK = "urn:ietf:wg:oauth:2.0:oob";
  function callbackUrl() {
    return bridge.absent ? NO_CALLBACK : new URL(bridge.url("/widget/api/direct_login/callback"), location.href).href;
  }
  // Said while an instance's sign-in page is open. open(): opens it, now and
  // again if asked, and gives its window; onstop: the user gave up.
  function signInWaiting(domain, open, onstop) {
    let page = open();
    return waitingDialog({
      title: "Waiting for " + domain,
      text: "Approve the sign-in on the page that opened. This closes by itself once you have.",
      again: () => { page = open(); },
      onstop: () => {
        try { if (page && !page.closed) page.close(); } catch (e) { /* it stays, then */ }
        if (onstop) onstop();
      },
    });
  }
  const heldTokens = {}; // when the browser keeps nothing
  const browserLogins = {
    all() { return Object.assign({}, recall(TOKENS_KEY), heldTokens); },
    token(domain) { const l = this.all()[domain]; return l && typeof l.token === "string" ? l.token : null; },
    // Sign-ins that may post (write scope): [{domain, token, handle}].
    posting() { return Object.entries(this.all()).filter(([, l]) => l && l.write && typeof l.token === "string").map(([d, l]) => ({ domain: d, token: l.token, handle: l.handle || "" })); },
    keep(domain, login) {
      heldTokens[domain] = login;
      const kept = recall(TOKENS_KEY);
      kept[domain] = login;
      remember(TOKENS_KEY, kept);
    },
    drop(domain) {
      delete heldTokens[domain];
      const kept = recall(TOKENS_KEY);
      delete kept[domain];
      remember(TOKENS_KEY, kept);
    },
    // The app registered there for these scopes ("read", or "read write" to
    // post), one each: an app can't hand out more than it was made with.
    // pasted: the instance shows the code to copy, instead of sending it to
    // the bridge (which needs a session there).
    async app(domain, scopes, pasted) {
      scopes = scopes || "read";
      const key = scopes === "read" ? domain : domain + " " + scopes;
      const kept = recall(APPS_KEY);
      const callback = pasted ? NO_CALLBACK : callbackUrl();
      if (kept[key] && kept[key].callback === callback) return kept[key];
      const form = { client_name: "Fediverse Bridge Widget", redirect_uris: callback, scopes: scopes };
      if (/^https?:$/.test(location.protocol)) form.website = location.origin;
      const made = await askInstance(domain, "/api/v1/apps", { form: form });
      if (typeof made.client_id !== "string" || typeof made.client_secret !== "string") throw new DirectFailure("Sign-in isn't available there.");
      kept[key] = { id: made.client_id, secret: made.client_secret, callback: callback, scopes: scopes };
      remember(APPS_KEY, kept);
      return kept[key];
    },
    async finish(domain, form, scopes, pasted) {
      scopes = scopes || "read";
      const app = await this.app(domain, scopes, pasted);
      const answer = await askInstance(domain, "/oauth/token", {
        form: Object.assign({ client_id: app.id, client_secret: app.secret, redirect_uri: app.callback, scope: scopes }, form),
      });
      if (typeof answer.access_token !== "string") throw new DirectFailure(domain + " didn't sign you in.");
      let handle = "";
      try { handle = "@" + (await askInstance(domain, "/api/v1/accounts/verify_credentials", { token: answer.access_token })).acct; } catch (e) {}
      const login = { token: answer.access_token, handle: handle };
      if (scopes !== "read") Object.assign(login, { write: true, scopes: scopes });
      this.keep(domain, login);
    },
    withPassword(domain, username, password, write) { return this.finish(domain, { grant_type: "password", username: username, password: password }, write ? POSTING_SCOPES : "read"); },
    // Opens the instance's page, and waits for the user to come back.
    // newState(): a one-time state from the bridge; codeFor(state): the code
    // the instance sent it there with, once it has. write: a sign-in that
    // may post, too. open(url) gives the window, if it can.
    async withOAuth(domain, family, newState, codeFor, open, write) {
      let waiting = null;
      try {
        return await this.askedThere(domain, family, newState, codeFor, (url, wait) => {
          if (wait) waiting = signInWaiting(domain, () => open(url));
          else open(url);
          return waiting;
        }, write);
      } finally {
        if (waiting) waiting.close();
      }
    },
    // open(url, wait): opens the page and, to wait on it, says so in a
    // dialog, which it gives.
    async askedThere(domain, family, newState, codeFor, open, write) {
      const scopes = write ? POSTING_SCOPES : "read";
      if (write && family === "misskey") throw new Error("Posting from Misskey-family instances isn't supported yet.");
      if (family === "misskey") {
        const session = crypto.randomUUID();
        const ask = { name: "Fediverse Bridge Widget", permission: "read:account" };
        if (!bridge.absent) ask.callback = callbackUrl();
        const waiting = open("https://" + domain + "/miauth/" + session + "?" + new URLSearchParams(ask), true);
        for (let i = 0; i < 90; i++) {
          await new Promise((r) => setTimeout(r, 2000));
          waiting.check();
          let answer = {};
          try { answer = await askInstance(domain, "/api/miauth/" + session + "/check", { json: {} }); } catch (e) {}
          waiting.check();
          if (answer.ok && typeof answer.token === "string") {
            this.keep(domain, { token: answer.token, handle: obj(answer.user).username ? "@" + answer.user.username : "" });
            return;
          }
        }
        throw new Error("Sign-in wasn't finished.");
      }
      if (bridge.absent || !newState) {
        const app = await this.app(domain, scopes, true);
        open("https://" + domain + "/oauth/authorize?" + new URLSearchParams({ client_id: app.id, redirect_uri: app.callback, response_type: "code", scope: scopes }));
        const code = await askText("Sign in to " + domain, "Code", "Allow access on " + domain + ", then paste the code it shows here.");
        if (!code) throw new Error("Sign-in wasn't finished.");
        return this.finish(domain, { grant_type: "authorization_code", code: code.trim() }, scopes, true);
      }
      const [app, state] = await Promise.all([this.app(domain, scopes), newState()]);
      const waiting = open("https://" + domain + "/oauth/authorize?" + new URLSearchParams({ client_id: app.id, redirect_uri: app.callback, response_type: "code", scope: scopes, state: state }), true);
      for (let i = 0; i < 90; i++) {
        await new Promise((r) => setTimeout(r, 2000));
        waiting.check();
        const answer = await codeFor(state);
        waiting.check();
        if (answer.error) throw new Error("Sign-in failed or was cancelled.");
        if (answer.code) return this.finish(domain, { grant_type: "authorization_code", code: answer.code }, scopes);
      }
      throw new Error("Sign-in wasn't finished.");
    },
    async signOut(domain) {
      const l = this.all()[domain] || {};
      const token = this.token(domain), app = recall(APPS_KEY)[l.scopes && l.scopes !== "read" ? domain + " " + l.scopes : domain];
      this.drop(domain);
      if (token && app) await askInstance(domain, "/oauth/revoke", { form: { client_id: app.id, client_secret: app.secret, token: token } }).catch(() => {});
    },
  };

  // Whether host's public block list has domain, or a domain it is under,
  // suspended. By digest too: some names on it are partly hidden.
  async function blocksDomain(host, domain) {
    const labels = domain.toLowerCase().replace(/:\d+$/, "").split(".");
    const names = labels.slice(0, -1).map((l, i) => labels.slice(i).join("."));
    const digests = await Promise.all(names.map(async (n) =>
      [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(n)))].map((b) => b.toString(16).padStart(2, "0")).join("")));
    const blocks = await askInstance(host, "/api/v1/instance/domain_blocks", { timeout: 8000 });
    return list(blocks).some((b) => isObject(b) && b.severity === "suspend" && (names.includes(b.domain) || digests.includes(b.digest)));
  }

  // Acting as the user's own account: their instance does it.

  // login: {domain, token}. Mastodon's API (Pleroma, Akkoma and
  // GoToSocial have it too). Errors are the instance's words.
  const onInstance = {
    ask(login, path, opts) { return askInstance(login.domain, path, Object.assign({ token: login.token, acting: true, timeout: 30000 }, opts || {})); },
    // The post as the instance has it, for this account: from it straight,
    // or looked up (and fetched) by its link. null: it can't be had there.
    // Throws when the instance couldn't look.
    async find(login, post) {
      if (post.local_domain === login.domain && post.local_id) {
        try { return await this.ask(login, "/api/v1/statuses/" + encodeURIComponent(post.local_id)); } catch (e) { /* by its link, then */ }
      }
      const found = await this.ask(login, "/api/v2/search?" + new URLSearchParams({ q: post.uri, resolve: "true", type: "statuses", limit: "1" }));
      const status = list(obj(found).statuses)[0];
      return isObject(status) && typeof status.id === "string" ? status : null;
    },
    favourite(login, id, undo) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id) + (undo ? "/unfavourite" : "/favourite"), { form: {} }); },
    // An emoji reaction, on Pleroma or Akkoma: name as they give it.
    react(login, id, name, undo) {
      return this.ask(login, "/api/v1/pleroma/statuses/" + encodeURIComponent(id) + "/reactions/" + encodeURIComponent(name), { method: undo ? "DELETE" : "PUT", form: {} });
    },
    reblog(login, id, undo) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id) + (undo ? "/unreblog" : "/reblog"), { form: {} }); },
    // A file for a post: its media id, once the instance has it ready.
    async upload(login, file, description) {
      const form = new FormData();
      form.append("file", file, file.name);
      if (description) form.append("description", description);
      const media = obj(await this.ask(login, "/api/v2/media", { multipart: form, timeout: 120000 }));
      if (typeof media.id !== "string") throw new Error(login.domain + " didn't take the file.");
      // A video is ready a little later (202, no url yet).
      for (let i = 0; !media.url && i < 30; i++) {
        await new Promise((r) => setTimeout(r, 2000));
        try { if (obj(await this.ask(login, "/api/v1/media/" + encodeURIComponent(media.id))).url) break; } catch (e) { break; }
      }
      return media.id;
    },
    // fields: Mastodon's POST /api/v1/statuses ones.
    post(login, fields) { return this.ask(login, "/api/v1/statuses", { json: fields }); },
    edit(login, id, fields) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id), { json: fields, method: "PUT" }); },
    // The account's own post: as it was written (text, spoiler_text), as
    // it stands, and taken down.
    source(login, id) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id) + "/source"); },
    status(login, id) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id)); },
    remove(login, id) { return this.ask(login, "/api/v1/statuses/" + encodeURIComponent(id), { method: "DELETE" }); },
  };
