import { useEffect, useRef, type ReactNode } from 'react';

interface ModalProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  /**
   * Set for dialogs whose content cannot be recovered once dismissed (the
   * generated-password reveal), which must not close on backdrop or Escape.
   */
  dismissible?: boolean;
}

export function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  dismissible = true,
}: ModalProps): JSX.Element | null {
  const dialogRef = useRef<HTMLDivElement>(null);

  // Escape-to-close and focus handling are not free with a plain div, so both
  // are wired up explicitly rather than relying on <dialog> (whose styling and
  // backdrop support still vary).
  useEffect(() => {
    if (!open) return;

    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape' && dismissible) onClose();
    };
    window.addEventListener('keydown', onKeyDown);

    // Move focus into the dialog so keyboard and screen-reader users are not
    // left behind on the trigger button.
    const previouslyFocused = document.activeElement as HTMLElement | null;
    dialogRef.current?.focus();

    return () => {
      window.removeEventListener('keydown', onKeyDown);
      previouslyFocused?.focus();
    };
  }, [open, onClose, dismissible]);

  if (!open) return null;

  return (
    <div
      className="modal-backdrop"
      onClick={dismissible ? onClose : undefined}
      role="presentation"
    >
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="modal-title"
        tabIndex={-1}
        ref={dialogRef}
        // Clicks inside must not bubble to the backdrop's close handler.
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <h2 id="modal-title">{title}</h2>
          {dismissible ? (
            <button
              type="button"
              className="btn btn-icon"
              onClick={onClose}
              aria-label="Close dialog"
            >
              &times;
            </button>
          ) : null}
        </div>

        <div className="modal-body">{children}</div>
        {footer ? <div className="modal-footer">{footer}</div> : null}
      </div>
    </div>
  );
}

export default Modal;
