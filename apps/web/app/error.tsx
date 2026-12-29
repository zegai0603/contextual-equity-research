"use client";

export default function ErrorBoundary({ reset }: { error: Error; reset: () => void }) {
  return (
    <div className="page">
      <header className="pageLead">
        <h1 className="leadSentence">This page failed to render.</h1>
        <p className="leadNote">The API may be unreachable. Showing a page never changes an order or a setting.</p>
        <button className="textButton" type="button" onClick={reset}>Try again</button>
      </header>
    </div>
  );
}
