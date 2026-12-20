import { NextRequest, NextResponse } from "next/server";
import { brainConfig } from "@/lib/brain";

// Gambly's odds board (a Telegram Mini App, /gambly), passed through to the
// Mac, where Jarvis hands it to Gambly's own server. Not behind the site
// password and without the brain token: Gambly checks its own key (in the
// link the bot's button opens, then a cookie), and the Mac only passes
// /gambly/* on to Gambly, nothing else of Jarvis.

export const dynamic = "force-dynamic";

const KEEP = ["content-type", "cache-control", "location"];

async function forward(request: NextRequest, path: string[] | undefined, method: "GET" | "POST") {
  const cfg = brainConfig();
  if (!cfg) return new NextResponse("The website isn't connected to the Mac.", { status: 503 });
  const key = request.cookies.get("gambly_key")?.value;
  const headers: Record<string, string> = {
    "ngrok-skip-browser-warning": "1", // skip ngrok's free-tier browser page
    "x-forwarded-for": request.headers.get("x-forwarded-for") ?? "unknown",
    "accept-encoding": "gzip",
    "user-agent": request.headers.get("user-agent") ?? "",
  };
  if (key) headers.cookie = `gambly_key=${key}`; // only Gambly's own cookie, never the site's
  const type = request.headers.get("content-type");
  if (type) headers["content-type"] = type;
  let res: Response;
  try {
    res = await fetch(`${cfg.url}/gambly/${(path ?? []).map(encodeURIComponent).join("/")}${request.nextUrl.search}`, {
      method,
      headers,
      body: method === "POST" ? await request.text() : undefined,
      redirect: "manual",
      cache: "no-store",
      signal: AbortSignal.timeout(60_000),
    });
  } catch {
    return new NextResponse("The Mac didn't answer. Is Jarvis running?", { status: 502 });
  }
  const out = new Headers();
  for (const name of KEEP) {
    const v = res.headers.get(name);
    if (v) out.set(name, v);
  }
  for (const c of res.headers.getSetCookie()) out.append("set-cookie", c);
  let body: BodyInit | null = res.status === 204 || res.status === 304 ? null : await res.arrayBuffer();
  if (body && (res.headers.get("content-type") ?? "").includes("text/html")) {
    // Gambly's page uses relative addresses (data, multi, ...): anchor them under /gambly/
    body = new TextDecoder().decode(body).replace(/<head>/i, '<head><base href="/gambly/">');
  }
  return new NextResponse(body, { status: res.status, headers: out });
}

type Ctx = { params: Promise<{ path?: string[] }> };

export async function GET(request: NextRequest, { params }: Ctx) {
  return forward(request, (await params).path, "GET");
}

export async function POST(request: NextRequest, { params }: Ctx) {
  return forward(request, (await params).path, "POST");
}
