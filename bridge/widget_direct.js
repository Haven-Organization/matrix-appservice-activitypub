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
        method: opts.json || opts.form ? "POST" : "GET", headers: headers, signal: abort.signal, credentials: "omit", referrerPolicy: "no-referrer",
        body: opts.json ? JSON.stringify(opts.json) : opts.form ? new URLSearchParams(opts.form) : undefined,
      });
      if (res.status === 401 || res.status === 403 || res.status === 422) throw new NeedsLogin(domain + " needs you to be signed in.", res.status);
      if (!res.ok) throw new DirectFailure(domain + " answered " + res.status + ".");
      return await res.json();
    } catch (e) {
      if (e instanceof NeedsLogin || e instanceof DirectFailure) throw e;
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
        const kind = mime.startsWith("image/") ? "image" : mime.startsWith("video/") ? "video" : null;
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
    async timeline(domain, family, local, maxId, token, timeout) {
      let raw, posts;
      if (family === "misskey") {
        const body = { limit: DIRECT_PAGE };
        if (token) body.i = token;
        if (maxId) body.untilId = maxId;
        raw = await askInstance(domain, "/api/notes/" + (local ? "local" : "global") + "-timeline", { json: body, timeout: timeout });
        posts = list(raw).map((n) => directNote(n, domain));
      } else {
        const q = new URLSearchParams(Object.assign({ local: local ? "true" : "false", limit: DIRECT_PAGE }, maxId ? { max_id: maxId } : {}));
        raw = await askInstance(domain, "/api/v1/timelines/public?" + q, { token: token, timeout: timeout });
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
  // Where an instance sends the user back to: the bridge, which hands the
  // code to the page. Without one, the instance shows the code to copy here.
  const NO_CALLBACK = "urn:ietf:wg:oauth:2.0:oob";
  function callbackUrl() {
    return bridge.absent ? NO_CALLBACK : new URL(bridge.url("/widget/api/direct_login/callback"), location.href).href;
  }
  const heldTokens = {}; // when the browser keeps nothing
  const browserLogins = {
    all() { return Object.assign({}, recall(TOKENS_KEY), heldTokens); },
    token(domain) { const l = this.all()[domain]; return l && typeof l.token === "string" ? l.token : null; },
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
    async app(domain) {
      const kept = recall(APPS_KEY);
      const callback = callbackUrl();
      if (kept[domain] && kept[domain].callback === callback) return kept[domain];
      const form = { client_name: "Fediverse Bridge Widget", redirect_uris: callback, scopes: "read" };
      if (/^https?:$/.test(location.protocol)) form.website = location.origin;
      const made = await askInstance(domain, "/api/v1/apps", { form: form });
      if (typeof made.client_id !== "string" || typeof made.client_secret !== "string") throw new DirectFailure("Sign-in isn't available there.");
      kept[domain] = { id: made.client_id, secret: made.client_secret, callback: callback };
      remember(APPS_KEY, kept);
      return kept[domain];
    },
    async finish(domain, form) {
      const app = await this.app(domain);
      const answer = await askInstance(domain, "/oauth/token", {
        form: Object.assign({ client_id: app.id, client_secret: app.secret, redirect_uri: app.callback, scope: "read" }, form),
      });
      if (typeof answer.access_token !== "string") throw new DirectFailure(domain + " didn't sign you in.");
      let handle = "";
      try { handle = "@" + (await askInstance(domain, "/api/v1/accounts/verify_credentials", { token: answer.access_token })).acct; } catch (e) {}
      this.keep(domain, { token: answer.access_token, handle: handle });
    },
    withPassword(domain, username, password) { return this.finish(domain, { grant_type: "password", username: username, password: password }); },
    // Opens the instance's page, and waits for the user to come back.
    // newState(): a one-time state from the bridge; codeFor(state): the code
    // the instance sent it there with, once it has.
    async withOAuth(domain, family, newState, codeFor, open) {
      if (family === "misskey") {
        const session = crypto.randomUUID();
        const ask = { name: "Fediverse Bridge Widget", permission: "read:account" };
        if (!bridge.absent) ask.callback = callbackUrl();
        open("https://" + domain + "/miauth/" + session + "?" + new URLSearchParams(ask));
        for (let i = 0; i < 90; i++) {
          await new Promise((r) => setTimeout(r, 2000));
          let answer = {};
          try { answer = await askInstance(domain, "/api/miauth/" + session + "/check", { json: {} }); } catch (e) {}
          if (answer.ok && typeof answer.token === "string") {
            this.keep(domain, { token: answer.token, handle: obj(answer.user).username ? "@" + answer.user.username : "" });
            return;
          }
        }
        throw new Error("Sign-in wasn't finished.");
      }
      if (bridge.absent) {
        const app = await this.app(domain);
        open("https://" + domain + "/oauth/authorize?" + new URLSearchParams({ client_id: app.id, redirect_uri: app.callback, response_type: "code", scope: "read" }));
        const code = await askText("Sign in to " + domain, "Code", "Allow access on " + domain + ", then paste the code it shows here.");
        if (!code) throw new Error("Sign-in wasn't finished.");
        return this.finish(domain, { grant_type: "authorization_code", code: code.trim() });
      }
      const [app, state] = await Promise.all([this.app(domain), newState()]);
      open("https://" + domain + "/oauth/authorize?" + new URLSearchParams({ client_id: app.id, redirect_uri: app.callback, response_type: "code", scope: "read", state: state }));
      for (let i = 0; i < 90; i++) {
        await new Promise((r) => setTimeout(r, 2000));
        const answer = await codeFor(state);
        if (answer.error) throw new Error("Sign-in failed or was cancelled.");
        if (answer.code) return this.finish(domain, { grant_type: "authorization_code", code: answer.code });
      }
      throw new Error("Sign-in wasn't finished.");
    },
    async signOut(domain) {
      const token = this.token(domain), app = recall(APPS_KEY)[domain];
      this.drop(domain);
      if (token && app) await askInstance(domain, "/oauth/revoke", { form: { client_id: app.id, client_secret: app.secret, token: token } }).catch(() => {});
    },
  };
