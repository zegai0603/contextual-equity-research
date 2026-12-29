import Link from "next/link";

export default function NotFound() {
  return (
    <div className="page">
      <header className="pageLead">
        <h1 className="leadSentence">There is no page at this address.</h1>
        <p className="leadNote"><Link href="/">Go to the overview</Link></p>
      </header>
    </div>
  );
}
