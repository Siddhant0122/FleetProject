interface SpinnerProps {
  label?: string;
  /** Renders centred in a tall box, for whole-panel loading states. */
  block?: boolean;
}

export function Spinner({ label = 'Loading', block = false }: SpinnerProps): JSX.Element {
  const spinner = (
    <span className="spinner" role="status" aria-live="polite">
      <span className="spinner-circle" aria-hidden="true" />
      <span className="spinner-label">{label}</span>
    </span>
  );

  if (!block) return spinner;
  return <div className="spinner-block">{spinner}</div>;
}

export default Spinner;
