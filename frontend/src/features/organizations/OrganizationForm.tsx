import { useState, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { createOrganization, updateOrganization } from '../../api/organizations';
import { useToast } from '../../components/Toast';
import { errorMessage } from '../../utils/errors';
import type { Organization } from '../../types/api';

interface OrganizationFormProps {
  organization?: Organization;
  onDone: () => void;
}

/** Slugs are URL-visible tenant identifiers, so keep them boring and stable. */
function slugify(value: string): string {
  return value
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48);
}

export function OrganizationForm({
  organization,
  onDone,
}: OrganizationFormProps): JSX.Element {
  const isEdit = organization !== undefined;
  const queryClient = useQueryClient();
  const toast = useToast();

  const [name, setName] = useState(organization?.name ?? '');
  const [slug, setSlug] = useState(organization?.slug ?? '');
  const [slugTouched, setSlugTouched] = useState(isEdit);
  const [contactEmail, setContactEmail] = useState(organization?.contact_email ?? '');
  const [isActive, setIsActive] = useState(organization?.is_active ?? true);
  const [error, setError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: async () => {
      if (isEdit) {
        return updateOrganization(organization.id, {
          name,
          contact_email: contactEmail.length > 0 ? contactEmail : undefined,
          is_active: isActive,
        });
      }
      return createOrganization({
        name,
        slug,
        contact_email: contactEmail.length > 0 ? contactEmail : undefined,
      });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['organizations'] });
      toast.success(isEdit ? 'Organization updated.' : 'Organization created.');
      onDone();
    },
    onError: (cause) => setError(errorMessage(cause)),
  });

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    setError(null);
    mutation.mutate();
  };

  const invalid = name.trim().length === 0 || (!isEdit && slug.trim().length === 0);

  return (
    <form className="stacked-form" onSubmit={handleSubmit} noValidate>
      {error ? (
        <div className="form-error" role="alert">
          {error}
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="org-name">Name</label>
        <input
          id="org-name"
          type="text"
          required
          value={name}
          onChange={(event) => {
            setName(event.target.value);
            // Auto-derive the slug until the user edits it themselves.
            if (!slugTouched && !isEdit) setSlug(slugify(event.target.value));
          }}
        />
      </div>

      {!isEdit ? (
        <div className="form-field">
          <label htmlFor="org-slug">Slug</label>
          <input
            id="org-slug"
            type="text"
            required
            value={slug}
            onChange={(event) => {
              setSlugTouched(true);
              setSlug(slugify(event.target.value));
            }}
          />
          <p className="form-hint">
            Lowercase identifier, permanent once created.
          </p>
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="org-contact">Contact email</label>
        <input
          id="org-contact"
          type="email"
          value={contactEmail}
          onChange={(event) => setContactEmail(event.target.value)}
        />
      </div>

      {isEdit ? (
        <div className="form-field form-field-inline">
          <input
            id="org-active"
            type="checkbox"
            checked={isActive}
            onChange={(event) => setIsActive(event.target.checked)}
          />
          <label htmlFor="org-active">Active</label>
        </div>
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
          {mutation.isPending
            ? 'Saving…'
            : isEdit
              ? 'Save changes'
              : 'Create organization'}
        </button>
      </div>
    </form>
  );
}

export default OrganizationForm;
