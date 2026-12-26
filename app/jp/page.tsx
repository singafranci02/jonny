"use client";

// Jarvis Japanese. For now (step 1 of the plan) it goes straight to the audio
// check; the translator itself will live here once the check passes.

import { useEffect } from "react";

export default function JapanesePage() {
  useEffect(() => {
    window.location.replace(`/jp/check${window.location.search}${window.location.hash}`);
  }, []);
  return <p style={{ padding: 24 }}>Opening the audio check…</p>;
}
