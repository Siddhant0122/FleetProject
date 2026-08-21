import { useState, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { createOrganizationUser, updateOrganizationUser } from '../../api/users';
import Modal from '../../components/Modal';
import { useToast } from '../../components/Toast';
import { errorMessage } from '../../utils/errors';
import type { Role, User, UserCreated } from '../../types/api';

interface UserFormProps {
  organizationId: string;
  /** Present for edit, absent for invite. */
  user?: User;
  onDone: () => void;
  /**
   * Invoked with the created user when the server returned a one-time
   * password. The owning page handles the reveal so the dialog replaces this
   * form's modal rather than stacking inside it.
   */
  onCreated?: (created: UserCreated) => void;
}

const ROLE_OPTIONS: { value: Role; label: string; hint: string }[] = [
  {
    value: 'ORG_USER',
    label: 'Organization user',
    hint: 'Read access to the fleet and its trips.',
  },
  {
    value: 'ORG_ADMIN',
    label: 'Organization admin',
    hint: 'Manages vehicles, routes and trips for this organization.',
  },
];

/**
 * Reveals a server-generated password exactly once.
 *
 * Not dismissible by backdrop or Escape: the plaintext exists nowhere else, and
 * an accidental click would strand the new user with no way in.
 */
export function GeneratedPasswordModal({
  created,
  onClose,
}: {
  created: UserCreated;
  onClose: () => void;
}): JSX.Element {
  const [copied, setCopied] = useState(false);
  const password = created.generated_password ?? '';

  const handleCopy = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(password);
      setCopied(true);
    } catch {
      // Clipboard access needs a secure context and can be denied; the value
      // is on screen and selectable, so this is a non-event.
      setCopied(false);
    }
  };

  return (
    <Modal
      open
      dismissible={false}
      title="Save this password now"
      onClose={onClose}
      footer={
        <button type="button" className="btn btn-primary" onClick={onClose}>
          I have saved it
        </button>
      }
    >
      <p className="modal-warning" role="alert">
        This password will not be shown again. Copy it now and share it with{' '}
        {created.email} over a secure channel.
      </p>

      <div className="credential-reveal">
        <code className="credential-value">{password}</code>
        <button type="button" className="btn btn-secondary" onClick={() => void handleCopy()}>
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <p className="form-hint" aria-live="polite">
        {copied ? 'Password copied to your clipboard.' : ''}
      </p>
    </Modal>
  );
}

export function UserForm({
  organizationId,
  user,
  onDone,
  onCreated,
}: UserFormProps): JSX.Element {
  const isEdit = user !== undefined;
  const queryClient = useQueryClient();
  const toast = useToast();

  const [email, setEmail] = useState(user?.email ?? '');
  const [fullName, setFullName] = useState(user?.full_name ?? '');
  const [role, setRole] = useState<Role>(user?.role ?? 'ORG_USER');
  const [receivesAlerts, setReceivesAlerts] = useState(user?.receives_alerts ?? false);
  const [isActive, setIsActive] = useState(user?.is_active ?? true);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<UserCreated | null>(null);

  const mutation = useMutation({
    mutationFn: async () => {
      if (isEdit) {
        return updateOrganizationUser(organizationId, user.id, {
          full_name: fullName,
          role,
          is_active: isActive,
          receives_alerts: receivesAlerts,
        });
      }
      // No password field: letting the server generate one avoids ever putting
      // an operator-chosen credential through this form.
      return createOrganizationUser(organizationId, {
        email,
        full_name: fullName,
        role,
        receives_alerts: receivesAlerts,
      });
    },
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ['organizations', organizationId, 'users'] });
      void queryClient.invalidateQueries({ queryKey: ['organizations'] });

      if (isEdit) {
        toast.success('User updated.');
        onDone();
        return;
      }

      const createdUser = result as UserCreated;
      if (createdUser.generated_password) {
        // Hand the reveal to the parent when it offered to own it; otherwise
        // fall back to rendering it here so this form still works standalone.
        if (onCreated) {
          onCreated(createdUser);
        } else {
          setCreated(createdUser);
        }
      } else {
        toast.success('User invited.');
        onDone();
      }
    },
    onError: (cause) => setError(errorMessage(cause)),
  });

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    setError(null);
    mutation.mutate();
  };

  const invalid =
    fullName.trim().length === 0 || (!isEdit && email.trim().length === 0);

  if (created) {
    return (
      <GeneratedPasswordModal
        created={created}
        onClose={() => {
          setCreated(null);
          onDone();
        }}
      />
    );
  }

  return (
    <form className="stacked-form" onSubmit={handleSubmit} noValidate>
      {error ? (
        <div className="form-error" role="alert">
          {error}
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="user-email">Email</label>
        <input
          id="user-email"
          type="email"
          required
          value={email}
          disabled={isEdit}
          onChange={(event) => setEmail(event.target.value)}
        />
        {isEdit ? <p className="form-hint">Email cannot be changed.</p> : null}
      </div>

      <div className="form-field">
        <label htmlFor="user-name">Full name</label>
        <input
          id="user-name"
          type="text"
          required
          value={fullName}
          onChange={(event) => setFullName(event.target.value)}
        />
      </div>

      <div className="form-field">
        <label htmlFor="user-role">Role</label>
        <select
          id="user-role"
          value={role}
          onChange={(event) => setRole(event.target.value as Role)}
        >
          {ROLE_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <p className="form-hint">
          {ROLE_OPTIONS.find((option) => option.value === role)?.hint}
        </p>
      </div>

      <div className="form-field form-field-inline">
        <input
          id="user-alerts"
          type="checkbox"
          checked={receivesAlerts}
          onChange={(event) => setReceivesAlerts(event.target.checked)}
        />
        <label htmlFor="user-alerts">Receives alert emails</label>
      </div>

      {isEdit ? (
        <div className="form-field form-field-inline">
          <input
            id="user-active"
            type="checkbox"
            checked={isActive}
            onChange={(event) => setIsActive(event.target.checked)}
          />
          <label htmlFor="user-active">Active</label>
        </div>
      ) : null}

      {!isEdit ? (
        <p className="form-hint">
          A one-time password is generated by the server and shown once after
          the user is created.
        </p>
      ) : null}

      <div className="form-actions">
        <button type="button" className="btn btn-secondary" onClick={onDone}>
          Cancel
        </button>
        <button
          type="submit"
          className="btn btn-primary"
          disabled={mutation.isPending || invalid}
        >
          {mutation.isPending ? 'Saving…' : isEdit ? 'Save changes' : 'Invite user'}
        </button>
      </div>
    </form>
  );
}

export default UserForm;
