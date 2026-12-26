import { NextRequest, NextResponse } from "next/server";
import { COOKIE_NAME, isValidSession } from "@/lib/auth";

export async function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;
  if (pathname.startsWith("/login") || pathname.startsWith("/api/login")) {
    return NextResponse.next();
  }
  // the Train app opens inside Telegram: the Mac checks Telegram's signature instead
  if (pathname === "/train" || pathname.startsWith("/api/train/")) {
    return NextResponse.next();
  }
  // Jarvis Japanese opens inside Telegram (or Safari from the /jp message): the Mac checks
  // Telegram's signature or the message's signed link token
  if (pathname === "/jp" || pathname.startsWith("/jp/") || pathname.startsWith("/api/jp/")) {
    return NextResponse.next();
  }
  // Gambly's odds board opens inside Telegram too: Gambly checks its own key
  if (pathname === "/gambly" || pathname.startsWith("/gambly/")) {
    return NextResponse.next();
  }
  const ok = await isValidSession(request.cookies.get(COOKIE_NAME)?.value);
  if (ok) return NextResponse.next();

  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ error: "unauthorized" }, { status: 401 });
  }
  const url = request.nextUrl.clone();
  url.pathname = "/login";
  return NextResponse.redirect(url);
}

export const config = {
  // protect everything except Next internals and static assets
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
