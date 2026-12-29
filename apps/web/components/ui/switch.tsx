"use client";

/** A segmented switch of buttons; the pressed one is the current choice. `name` reads out an option whose label is a symbol. */
export function Switch<T extends string>({ label, value, options, onChange, className = "rangeChips" }: {
  label: string;
  value: T;
  options: { value: T; label: string; name?: string }[];
  onChange: (value: T) => void;
  className?: string;
}) {
  return (
    <div className={className} role="group" aria-label={label}>
      {options.map((option) => (
        <button key={option.value} type="button" aria-pressed={option.value === value} aria-label={option.name} onClick={() => onChange(option.value)}>{option.label}</button>
      ))}
    </div>
  );
}
