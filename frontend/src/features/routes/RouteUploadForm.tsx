import { useRef, useState, type ChangeEvent, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { uploadRoute } from '../../api/routes';
import { useToast } from '../../components/Toast';
import { useOrgScope } from '../../hooks/useOrgScope';
import { errorMessage } from '../../utils/errors';
import { formatBytes } from '../../services/format';
import { KML_ACCEPT, KML_MAX_BYTES } from '../../utils/constants';

export function RouteUploadForm({ onDone }: { onDone?: () => void }): JSX.Element {
  const queryClient = useQueryClient();
  const toast = useToast();
  const { organizationId, canSelectOrg } = useOrgScope();

  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const reset = (): void => {
    setFile(null);
    setName('');
    setDescription('');
    setWarnings([]);
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  const mutation = useMutation({
    mutationFn: () =>
      uploadRoute({
        file: file!,
        name,
        description: description.length > 0 ? description : undefined,
        organizationId: canSelectOrg ? organizationId : null,
      }),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ['routes'] });
      toast.success('Route "' + result.route.name + '" uploaded.');
      // Warnings survive the reset: a parser that skipped malformed placemarks
      // still succeeded, and the user needs to see what was dropped.
      const returned = result.warnings;
      reset();
      setWarnings(returned);
      onDone?.();
    },
    onError: (cause) => setError(errorMessage(cause)),
  });

  /**
   * Client-side validation is a courtesy that saves a doomed 2 MiB upload; the
   * server validates the file properly regardless.
   */
  const handleFileChange = (event: ChangeEvent<HTMLInputElement>): void => {
    setError(null);
    setWarnings([]);
    const selected = event.target.files?.[0] ?? null;

    if (!selected) {
      setFile(null);
      return;
    }

    if (!selected.name.toLowerCase().endsWith('.kml')) {
      setError('Only .kml files are supported.');
      setFile(null);
      event.target.value = '';
      return;
    }

    if (selected.size > KML_MAX_BYTES) {
      setError(
        'That file is ' +
          formatBytes(selected.size) +
          '. The limit is ' +
          formatBytes(KML_MAX_BYTES) +
          '.',
      );
      setFile(null);
      event.target.value = '';
      return;
    }

    setFile(selected);
    // Default the route name to the filename so the common case is one click.
    if (name.length === 0) setName(selected.name.replace(/\.kml$/i, ''));
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    setError(null);
    if (!file) {
      setError('Choose a .kml file to upload.');
      return;
    }
    mutation.mutate();
  };

  return (
    <form className="stacked-form" onSubmit={handleSubmit} noValidate>
      {error ? (
        <div className="form-error" role="alert">
          {error}
        </div>
      ) : null}

      {warnings.length > 0 ? (
        <div className="form-warning" role="status">
          <p className="form-warning-title">Uploaded with warnings:</p>
          <ul>
            {warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="route-file">KML file</label>
        <input
          id="route-file"
          ref={fileInputRef}
          type="file"
          accept={KML_ACCEPT}
          required
          onChange={handleFileChange}
        />
        <p className="form-hint">
          Maximum {formatBytes(KML_MAX_BYTES)}.
          {file ? ' Selected: ' + file.name + ' (' + formatBytes(file.size) + ')' : ''}
        </p>
      </div>

      <div className="form-field">
        <label htmlFor="route-name">Route name</label>
        <input
          id="route-name"
          type="text"
          required
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </div>

      <div className="form-field">
        <label htmlFor="route-description">Description</label>
        <textarea
          id="route-description"
          rows={3}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />
      </div>

      <div className="form-actions">
        <button
          type="submit"
          className="btn btn-primary"
          disabled={mutation.isPending || !file || name.trim().length === 0}
        >
          {mutation.isPending ? 'Uploading…' : 'Upload route'}
        </button>
      </div>
    </form>
  );
}

export default RouteUploadForm;
