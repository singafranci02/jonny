import { NextRequest, NextResponse } from "next/server";
import { brainFetch } from "@/lib/brain";

// The Train app (a Telegram Mini App, /train). Not behind the site password:
// it opens inside Telegram, which signs who opened it (initData). This route
// forwards that signature; the Mac checks it against the bot token and that
// it's the owner's account, and this route adds the brain token as usual.

const ROUTES = new Set(["state", "lift", "finish", "skip", "weight"]);

async function forward(request: NextRequest, path: string[], method: "GET" | "POST") {
  const name = path.join("/");
  if (!ROUTES.has(name)) return NextResponse.json({ detail: "not found" }, { status: 404 });
  try {
    const res = await brainFetch(
      `/life/train/${name}${method === "GET" ? request.nextUrl.search : ""}`,
      {
        method,
        headers: {
          "content-type": "application/json",
          "x-telegram-init-data": request.headers.get("x-telegram-init-data") ?? "",
        },
        body: method === "POST" ? await request.text() : undefined,
      },
      30_000,
    );
    return new NextResponse(await res.text(), {
      status: res.status,
      headers: { "content-type": "application/json", "cache-control": "no-store" },
    });
  } catch {
    return NextResponse.json({ detail: "The Mac didn't answer. Is Jarvis running?" }, { status: 502 });
  }
}

type Ctx = { params: Promise<{ path: string[] }> };

export async function GET(request: NextRequest, { params }: Ctx) {
  return forward(request, (await params).path, "GET");
}

export async function POST(request: NextRequest, { params }: Ctx) {
  return forward(request, (await params).path, "POST");
}
