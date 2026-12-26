import { NextRequest, NextResponse } from "next/server";
import { brainFetch } from "@/lib/brain";

// Jarvis Japanese (a Telegram Mini App, /jp). Not behind the site password:
// inside Telegram the Mac checks Telegram's signature (initData); in Safari it
// checks the signed link token from the /jp message. This route forwards
// both, and adds the brain token as usual.

const ROUTES = new Set(["ping", "check"]);

async function forward(request: NextRequest, path: string[], method: "GET" | "POST") {
  const name = path.join("/");
  if (!ROUTES.has(name)) return NextResponse.json({ detail: "not found" }, { status: 404 });
  try {
    const res = await brainFetch(
      `/life/jp/${name}`,
      {
        method,
        headers: {
          "content-type": "application/json",
          "x-telegram-init-data": request.headers.get("x-telegram-init-data") ?? "",
          "x-jp-token": request.headers.get("x-jp-token") ?? "",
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
