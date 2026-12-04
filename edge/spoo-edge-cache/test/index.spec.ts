import {
  createExecutionContext,
  env,
  waitOnExecutionContext,
} from "cloudflare:test";
import { HttpResponse, http } from "msw";
import { setupServer } from "msw/node";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";

import fixtures from "../contract/fixtures.json";
import worker, { type EdgeClickMessage, lookupKey } from "../src/index";

// onUnhandledRequest: "error" is the disableNetConnect() of MSW — any
// outbound fetch a test didn't arm via expectOriginFetch fails loudly.
const server = setupServer();
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

/** Stub the next passthrough to origin and tag it so tests can assert
 * "this request reached origin" unambiguously. */
function expectOriginFetch(
  host = "https://spoo.me",
  path: string | RegExp = /.*/,
  method = "GET",
) {
  server.use(
    http.all(
      `${host}/*`,
      ({ request }) => {
        const url = new URL(request.url);
        const pathMatches =
          typeof path === "string"
            ? url.pathname === path
            : path.test(url.pathname);
        if (request.method !== method || !pathMatches) return undefined;
        return HttpResponse.text("origin-served");
      },
      { once: true },
    ),
  );
}

// The handler is typed for edge-ingress requests (IncomingRequestCfProperties);
// the cast below is the pattern CF's own worker templates use in tests.
type IncomingRequest = Request<unknown, IncomingRequestCfProperties>;

async function dispatch(request: Request): Promise<Response> {
  const ctx = createExecutionContext();
  const response = await worker.fetch(request as IncomingRequest, env, ctx);
  await waitOnExecutionContext(ctx);
  return response;
}

/** Build a request carrying request.cf.country like real edge ingress.
 * country=null simulates CF not populating the field. */
function geoRequest(url: string, country: string | null): Request {
  const cf = country === null ? {} : { country };
  return new Request(url, { cf } as RequestInit);
}

describe("contract fixtures", () => {
  for (const fixture of fixtures.entries) {
    it(`serves: ${fixture.name}`, async () => {
      await env.EDGE_CACHE.put(fixture.key, JSON.stringify(fixture.value));
      const code = fixture.key.split(":").slice(2).join(":");
      const response = await dispatch(
        new Request(`https://spoo.me/${encodeURIComponent(code)}`),
      );

      expect(response.status).toBe(fixture.expect.status);
      expect(response.headers.get("Location")).toBe(fixture.expect.location);
      expect(response.headers.get("X-Spoo-Edge")).toBe("hit");
      expect(response.headers.get("X-Robots-Tag")).toContain("noindex");
    });
  }

  for (const fixture of fixtures.geo_entries) {
    describe(`serves: ${fixture.name}`, () => {
      for (const geoCase of fixture.cases) {
        const label = geoCase.country ?? "(cf.country missing)";
        it(`${label} → ${geoCase.location}`, async () => {
          await env.EDGE_CACHE.put(fixture.key, JSON.stringify(fixture.value));
          const code = fixture.key.split(":").slice(2).join(":");
          const response = await dispatch(
            geoRequest(
              `https://spoo.me/${encodeURIComponent(code)}`,
              geoCase.country,
            ),
          );

          expect(response.status).toBe(fixture.value.status);
          expect(response.headers.get("Location")).toBe(geoCase.location);
          expect(response.headers.get("X-Spoo-Edge")).toBe("hit");
          // Geo responses vary per visitor — never cacheable downstream.
          expect(response.headers.get("Cache-Control")).toBe("no-store");
        });
      }
    });
  }

  const FB_UA = "facebookexternalhit/1.1";
  const CHROME_UA =
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0 Safari/537.36";

  for (const fixture of fixtures.og_entries) {
    it(`serves preview bots: ${fixture.name}`, async () => {
      await env.EDGE_CACHE.put(fixture.key, JSON.stringify(fixture.value));
      const code = fixture.key.split(":").slice(2).join(":");
      const response = await dispatch(
        new Request(`https://spoo.me/${encodeURIComponent(code)}`, {
          headers: { "user-agent": FB_UA },
        }),
      );

      expect(response.status).toBe(fixture.expect_preview.status);
      expect(await response.text()).toContain(
        fixture.expect_preview.body_contains,
      );
      expect(response.headers.get("Content-Type")).toContain("text/html");
      expect(response.headers.get("X-Spoo-Edge")).toBe("hit");
      expect(response.headers.get("X-Robots-Tag")).toContain("noindex");
    });

    it(`serves humans: ${fixture.name}`, async () => {
      await env.EDGE_CACHE.put(fixture.key, JSON.stringify(fixture.value));
      const code = fixture.key.split(":").slice(2).join(":");
      if (fixture.expect_human === "passthrough") {
        expectOriginFetch();
      }
      const response = await dispatch(
        new Request(`https://spoo.me/${encodeURIComponent(code)}`, {
          headers: { "user-agent": CHROME_UA },
        }),
      );

      if (fixture.expect_human === "passthrough") {
        expect(await response.text()).toBe("origin-served");
      } else {
        const expected = fixture.expect_human as {
          status: number;
          location: string;
        };
        expect(response.status).toBe(expected.status);
        expect(response.headers.get("Location")).toBe(expected.location);
      }
    });
  }

  it("?bot=1 bypasses the cache even when an og entry exists", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:ogdebug",
      JSON.stringify({ type: "og_only", status: 302, og_html: "<html></html>" }),
    );
    expectOriginFetch();
    const response = await dispatch(
      new Request("https://spoo.me/ogdebug?bot=1", {
        headers: { "user-agent": CHROME_UA },
      }),
    );
    expect(await response.text()).toBe("origin-served");
  });

  it("HEAD on an og entry gets the preview (200)", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:oghead",
      JSON.stringify({ type: "og_only", status: 302, og_html: "<html></html>" }),
    );
    const response = await dispatch(
      new Request("https://spoo.me/oghead", {
        method: "HEAD",
        headers: { "user-agent": CHROME_UA },
      }),
    );
    expect(response.status).toBe(200);
  });

  for (const fixture of fixtures.malformed) {
    it(`passes through: ${fixture.name}`, async () => {
      await env.EDGE_CACHE.put(fixture.key, fixture.raw);
      const code = fixture.key.split(":").slice(2).join(":");
      expectOriginFetch();
      const response = await dispatch(
        new Request(`https://spoo.me/${encodeURIComponent(code)}`),
      );

      expect(await response.text()).toBe("origin-served");
    });
  }
});

describe("serving behavior", () => {
  it("KV miss passes through to origin", async () => {
    expectOriginFetch("https://spoo.me", "/nothere");
    const response = await dispatch(new Request("https://spoo.me/nothere"));
    expect(await response.text()).toBe("origin-served");
    expect(response.headers.get("X-Spoo-Edge")).toBeNull();
  });

  it("HEAD is served from cache like GET", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:headcode",
      JSON.stringify({ type: "redirect", url: "https://example.com", status: 302 }),
    );
    const response = await dispatch(
      new Request("https://spoo.me/headcode", { method: "HEAD" }),
    );
    expect(response.status).toBe(302);
  });

  it("plain redirect entries never get Cache-Control", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:plaincc",
      JSON.stringify({ type: "redirect", url: "https://example.com", status: 302 }),
    );
    const response = await dispatch(
      geoRequest("https://spoo.me/plaincc", "IN"),
    );
    expect(response.status).toBe(302);
    expect(response.headers.get("Cache-Control")).toBeNull();
  });

  it("lowercase cf.country is normalized before rule lookup", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:geolc",
      JSON.stringify({
        type: "geo_redirect",
        url: "https://example.com/default",
        status: 302,
        rules: { IN: "https://example.in/" },
      }),
    );
    const response = await dispatch(geoRequest("https://spoo.me/geolc", "in"));
    expect(response.headers.get("Location")).toBe("https://example.in/");
  });

  it("www host is normalized to the canonical key", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:wwwcode",
      JSON.stringify({ type: "redirect", url: "https://example.com", status: 302 }),
    );
    const response = await dispatch(new Request("https://www.spoo.me/wwwcode"));
    expect(response.status).toBe(302);
  });

  it("?password= bypasses the cache even when an entry exists", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:pwcode",
      JSON.stringify({ type: "redirect", url: "https://example.com", status: 302 }),
    );
    expectOriginFetch();
    const response = await dispatch(
      new Request("https://spoo.me/pwcode?password=hunter2"),
    );
    expect(await response.text()).toBe("origin-served");
  });

  it("POST passes through untouched", async () => {
    expectOriginFetch("https://spoo.me", "/", "POST");
    const response = await dispatch(
      new Request("https://spoo.me/", { method: "POST", body: "url=x" }),
    );
    expect(await response.text()).toBe("origin-served");
  });

  it("a throwing KV binding fails open to origin", async () => {
    expectOriginFetch("https://spoo.me", "/failopen");
    const brokenEnv = {
      ...env,
      EDGE_CACHE: {
        get: () => {
          throw new Error("kv exploded");
        },
      },
    } as unknown as typeof env;
    const ctx = createExecutionContext();
    const response = await worker.fetch(
      new Request("https://spoo.me/failopen") as IncomingRequest,
      brokenEnv,
      ctx,
    );
    await waitOnExecutionContext(ctx);
    expect(await response.text()).toBe("origin-served");
  });
});

describe("lookupKey routing", () => {
  const cases: Array<[string, string | null]> = [
    ["https://spoo.me/abc1234", "cache:spoo.me:abc1234"],
    ["https://www.spoo.me/abc1234", "cache:spoo.me:abc1234"],
    ["https://spoo.me/%F0%9F%9A%80", "cache:spoo.me:🚀"],
    ["https://spoo.me/", null],
    ["https://spoo.me/api/v1/shorten", null],
    ["https://spoo.me/dashboard/urls", null],
    ["https://spoo.me/auth/login", null],
    ["https://spoo.me/oauth/google", null],
    ["https://spoo.me/static/app.css", null],
    ["https://spoo.me/stats/abc1234", null],
    ["https://spoo.me/favicon.ico", null],
    ["https://spoo.me/a/b", null],
    ["https://spoo.me/abc?password=x", null],
    // Next-owned single-segment pages: reserved aliases, exact-match skip.
    ["https://spoo.me/pricing", null],
    ["https://spoo.me/onboarding", null],
    ["https://spoo.me/relay/e", null],
    // ...but a reserved-adjacent alias keeps its lookup.
    ["https://spoo.me/aboutus", "cache:spoo.me:aboutus"],
    // /{code}+ is preview intent, never a key (emoji arrives encoded).
    ["https://spoo.me/abc1234+", null],
    ["https://spoo.me/%F0%9F%9A%80+", null],
  ];

  for (const [url, expected] of cases) {
    it(`${url} → ${expected}`, () => {
      expect(lookupKey(new Request(url))).toBe(expected);
    });
  }

  it("non-GET/HEAD methods never produce a key", () => {
    expect(
      lookupKey(new Request("https://spoo.me/abc", { method: "POST" })),
    ).toBeNull();
  });
});

// ── Click tracking ─────────────────────────────────────────────────────

const CHROME_UA = "Mozilla/5.0 (Macintosh) Chrome/126.0";

/** A CLICKS queue stand-in that records what the Worker sends. */
function clicksSpy(behavior: "ok" | "reject" | "throw" = "ok") {
  const sent: EdgeClickMessage[] = [];
  const queue = {
    send: async (message: EdgeClickMessage) => {
      if (behavior === "throw") throw new Error("queue down");
      if (behavior === "reject") return Promise.reject(new Error("queue down"));
      sent.push(message);
    },
  };
  return { sent, env: { ...env, CLICKS: queue } as unknown as Env };
}

async function dispatchWith(testEnv: Env, request: Request): Promise<Response> {
  const ctx = createExecutionContext();
  const response = await worker.fetch(request as IncomingRequest, testEnv, ctx);
  await waitOnExecutionContext(ctx);
  return response;
}

function trackedRequest(
  path: string,
  init: { headers?: Record<string, string>; cf?: object; method?: string } = {},
): Request {
  return new Request(`https://spoo.me${path}`, {
    method: init.method ?? "GET",
    headers: {
      "cf-ray": "8a1b2c3d4e5f-LHR",
      "cf-connecting-ip": "203.0.113.9",
      "user-agent": CHROME_UA,
      referer: "https://t.co/abc",
      ...init.headers,
    },
    cf: { country: "DE", city: "Berlin", ...init.cf },
  } as RequestInit);
}

describe("click tracking", () => {
  const redirect = { type: "redirect", url: "https://example.com/d", status: 302 };

  it("queues one message for a tracked redirect", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trk1",
      JSON.stringify({ ...redirect, track: true }),
    );
    const { sent, env: testEnv } = clicksSpy();
    const before = Date.now();

    const response = await dispatchWith(testEnv, trackedRequest("/trk1"));

    expect(response.status).toBe(302);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      host: "spoo.me",
      code: "trk1",
      ray: "8a1b2c3d4e5f-LHR",
      ip: "203.0.113.9",
      ua: CHROME_UA,
      referer: "https://t.co/abc",
      country: "DE",
      city: "Berlin",
      resolved_country: null,
      geo_matched: false,
      utm_source: null,
      utm_medium: null,
      utm_campaign: null,
    });
    expect(sent[0].ts).toBeGreaterThanOrEqual(before);
  });

  it("carries utm params from the query string", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trkutm",
      JSON.stringify({ ...redirect, track: true }),
    );
    const { sent, env: testEnv } = clicksSpy();

    await dispatchWith(
      testEnv,
      trackedRequest("/trkutm?utm_source=news&utm_medium=email&utm_campaign=dec"),
    );

    expect(sent[0]).toMatchObject({
      utm_source: "news",
      utm_medium: "email",
      utm_campaign: "dec",
    });
  });

  it("uses the canonical host and the decoded emoji code", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:🚀🚀",
      JSON.stringify({ ...redirect, track: true }),
    );
    const { sent, env: testEnv } = clicksSpy();

    const request = new Request(
      `https://www.spoo.me/${encodeURIComponent("🚀🚀")}`,
      { headers: { "cf-ray": "r-emoji" } },
    );
    await dispatchWith(testEnv, request);

    expect(sent[0]).toMatchObject({ host: "spoo.me", code: "🚀🚀" });
  });

  it("records the geo decision on a tracked geo redirect", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trkgeo",
      JSON.stringify({
        type: "geo_redirect",
        url: "https://example.com/default",
        status: 302,
        rules: { IN: "https://example.in/" },
        track: true,
      }),
    );
    const { sent, env: testEnv } = clicksSpy();

    await dispatchWith(testEnv, trackedRequest("/trkgeo", { cf: { country: "IN" } }));
    await dispatchWith(
      testEnv,
      trackedRequest("/trkgeo", {
        cf: { country: "DE" },
        headers: { "cf-ray": "r2" },
      }),
    );

    expect(sent[0]).toMatchObject({ resolved_country: "IN", geo_matched: true });
    expect(sent[1]).toMatchObject({ resolved_country: "DE", geo_matched: false });
  });

  it("emits null resolved_country for geo links when cf.country is missing", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:geono",
      JSON.stringify({
        type: "geo_redirect",
        url: "https://default.example",
        rules: { IN: "https://in.example" },
        status: 302,
        track: true,
      }),
    );
    const sent: EdgeClickMessage[] = [];
    const testEnv = {
      ...env,
      CLICKS: { send: async (m: EdgeClickMessage) => void sent.push(m) } as unknown as Queue<EdgeClickMessage>,
    };
    const ctx = createExecutionContext();
    const res = await worker.fetch(
      new Request("https://spoo.me/geono", {
        headers: { "cf-ray": "ray-no-country", "cf-connecting-ip": "1.2.3.4" },
      }),
      testEnv,
      ctx,
    );
    await waitOnExecutionContext(ctx);
    expect(res.status).toBe(302);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ resolved_country: null, geo_matched: false });
  });

  it("queues nothing when track is absent or false", async () => {
    await env.EDGE_CACHE.put("cache:spoo.me:plain1", JSON.stringify(redirect));
    await env.EDGE_CACHE.put(
      "cache:spoo.me:plain2",
      JSON.stringify({ ...redirect, track: false }),
    );
    const { sent, env: testEnv } = clicksSpy();

    await dispatchWith(testEnv, trackedRequest("/plain1"));
    await dispatchWith(testEnv, trackedRequest("/plain2"));

    expect(sent).toHaveLength(0);
  });

  it("queues nothing for HEAD", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trkhead",
      JSON.stringify({ ...redirect, track: true }),
    );
    const { sent, env: testEnv } = clicksSpy();

    const response = await dispatchWith(
      testEnv,
      trackedRequest("/trkhead", { method: "HEAD" }),
    );

    expect(response.status).toBe(302);
    expect(sent).toHaveLength(0);
  });

  it("queues nothing for an og_html preview response", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trkog",
      JSON.stringify({ ...redirect, track: true, og_html: "<html>card</html>" }),
    );
    const { sent, env: testEnv } = clicksSpy();

    const response = await dispatchWith(
      testEnv,
      trackedRequest("/trkog", { headers: { "user-agent": "facebookexternalhit/1.1" } }),
    );

    expect(await response.text()).toContain("card");
    expect(sent).toHaveLength(0);
  });

  it("still tracks a human on an entry that carries og_html", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:trkog2",
      JSON.stringify({ ...redirect, track: true, og_html: "<html>card</html>" }),
    );
    const { sent, env: testEnv } = clicksSpy();

    const response = await dispatchWith(testEnv, trackedRequest("/trkog2"));

    expect(response.status).toBe(302);
    expect(sent).toHaveLength(1);
  });

  it("queues nothing without a cf-ray to dedupe on", async () => {
    await env.EDGE_CACHE.put(
      "cache:spoo.me:noray",
      JSON.stringify({ ...redirect, track: true }),
    );
    const { sent, env: testEnv } = clicksSpy();

    const response = await dispatchWith(
      testEnv,
      new Request("https://spoo.me/noray"),
    );

    expect(response.status).toBe(302);
    expect(sent).toHaveLength(0);
  });

  for (const behavior of ["throw", "reject"] as const) {
    it(`a queue that ${behavior}s never affects the redirect`, async () => {
      await env.EDGE_CACHE.put(
        "cache:spoo.me:trkfail",
        JSON.stringify({ ...redirect, track: true }),
      );
      const { env: testEnv } = clicksSpy(behavior);

      const response = await dispatchWith(testEnv, trackedRequest("/trkfail"));

      expect(response.status).toBe(302);
      expect(response.headers.get("Location")).toBe("https://example.com/d");
      expect(response.headers.get("X-Spoo-Edge")).toBe("hit");
    });
  }
});

describe("click delivery", () => {
  const message: EdgeClickMessage = {
    host: "spoo.me",
    code: "abc",
    ts: 1_780_000_000_000,
    ray: "r1-LHR",
    ip: "203.0.113.9",
    ua: "UA",
    referer: null,
    country: "DE",
    city: null,
    resolved_country: null,
    geo_matched: false,
    utm_source: null,
    utm_medium: null,
    utm_campaign: null,
  };

  function fakeBatch(bodies: EdgeClickMessage[], attempts = 1) {
    const calls = { ackAll: 0, retryAll: 0 };
    const retryDelays: Array<number | undefined> = [];
    const batch = {
      queue: "edge-clicks-local",
      messages: bodies.map((body, i) => ({ id: String(i), body, attempts })),
      ackAll: () => void calls.ackAll++,
      retryAll: (opts?: { delaySeconds?: number }) => {
        calls.retryAll++;
        retryDelays.push(opts?.delaySeconds);
      },
    } as unknown as MessageBatch<EdgeClickMessage>;
    return { batch, calls, retryDelays };
  }

  async function deliver(batch: MessageBatch<EdgeClickMessage>, testEnv: Env = env) {
    await worker.queue(batch, testEnv);
  }

  async function hmacHex(secret: string, payload: string) {
    const key = await crypto.subtle.importKey(
      "raw",
      new TextEncoder().encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"],
    );
    const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(payload));
    return [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("");
  }

  it("posts one signed batch to origin and acks on 2xx", async () => {
    let seen: { headers: Headers; body: string } | undefined;
    server.use(
      http.post("http://localhost:8000/internal/v1/edge-clicks", async ({ request }) => {
        seen = { headers: request.headers, body: await request.text() };
        return HttpResponse.json({ accepted: 2, duplicate: 0, skipped: 0 });
      }),
    );
    const { batch, calls } = fakeBatch([message, { ...message, ray: "r2-LHR" }]);

    await deliver(batch);

    expect(calls).toEqual({ ackAll: 1, retryAll: 0 });
    expect(JSON.parse(seen!.body).clicks).toHaveLength(2);
    const timestamp = seen!.headers.get("X-Spoo-Edge-Timestamp")!;
    expect(Math.abs(Date.now() / 1000 - Number(timestamp))).toBeLessThan(10);
    expect(seen!.headers.get("X-Spoo-Edge-Key-Id")).toBe("k1");
    expect(seen!.headers.get("X-Spoo-Edge-Signature")).toBe(
      await hmacHex("test-secret", `${timestamp}.${seen!.body}`),
    );
  });

  it("retries the batch on a 5xx", async () => {
    server.use(
      http.post("http://localhost:8000/internal/v1/edge-clicks", () =>
        HttpResponse.text("boom", { status: 503 }),
      ),
    );
    const { batch, calls } = fakeBatch([message]);

    await deliver(batch);

    expect(calls).toEqual({ ackAll: 0, retryAll: 1 });
  });

  it("retries the batch on a network error", async () => {
    server.use(
      http.post("http://localhost:8000/internal/v1/edge-clicks", () =>
        HttpResponse.error(),
      ),
    );
    const { batch, calls } = fakeBatch([message]);

    await deliver(batch);

    expect(calls).toEqual({ ackAll: 0, retryAll: 1 });
  });

  for (const status of [401, 403, 404]) {
    it(`retries the batch on a ${status} so config errors dead-letter`, async () => {
      server.use(
        http.post("http://localhost:8000/internal/v1/edge-clicks", () =>
          HttpResponse.json({ error: "nope" }, { status }),
        ),
      );
      const { batch, calls } = fakeBatch([message]);

      await deliver(batch);

      expect(calls).toEqual({ ackAll: 0, retryAll: 1 });
    });
  }

  for (const status of [400, 413, 422]) {
    it(`acks and drops the batch on a ${status}`, async () => {
      server.use(
        http.post("http://localhost:8000/internal/v1/edge-clicks", () =>
          HttpResponse.json({ error: "bad body" }, { status }),
        ),
      );
      const { batch, calls } = fakeBatch([message]);

      await deliver(batch);

      expect(calls).toEqual({ ackAll: 1, retryAll: 0 });
    });
  }

  it("targets ORIGIN_OVERRIDE when set", async () => {
    let hit = false;
    server.use(
      http.post("http://127.0.0.1:8010/internal/v1/edge-clicks", () => {
        hit = true;
        return HttpResponse.json({});
      }),
    );
    const { batch, calls } = fakeBatch([message]);

    await deliver(batch, { ...env, ORIGIN_OVERRIDE: "http://127.0.0.1:8010" } as Env);

    expect(hit).toBe(true);
    expect(calls.ackAll).toBe(1);
  });

  it("retries without calling origin when the secret is missing", async () => {
    const { batch, calls } = fakeBatch([message]);

    await deliver(batch, { ...env, EDGE_CLICKS_SECRET: "" } as Env);

    expect(calls).toEqual({ ackAll: 0, retryAll: 1 });
  });
});
