import React, { useState } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { PhoneOutgoing } from 'lucide-react';
import { useAuth } from '../../auth/AuthProvider';
import { auth as authApi } from '../../api/endpoints';
import { useMutation } from '../../hooks/useApi';
import { Button, Card, ErrorState, Field, Input } from '../../components/ui';

/**
 * Sign-in, registration and password reset.
 *
 * Validation messages come from the API, which owns the password policy, so
 * the rules cannot drift between the two sides.
 */

function AuthLayout({ title, description, children, footer }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4 py-12">
      <div className="w-full max-w-md space-y-6">
        <div className="flex flex-col items-center gap-3 text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-primary">
            <PhoneOutgoing className="h-5 w-5 text-primary-foreground" aria-hidden />
          </div>
          <div>
            <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
            <p className="mt-1 text-sm text-muted-foreground">{description}</p>
          </div>
        </div>

        <Card className="p-6">{children}</Card>

        {footer && <p className="text-center text-sm text-muted-foreground">{footer}</p>}
      </div>
    </div>
  );
}

export function LoginPage() {
  const { login, isAuthenticated } = useAuth();
  const navigate = useNavigate();
  const [form, setForm] = useState({ email: '', password: '' });

  const { mutate, isPending, error } = useMutation(
    () => login(form.email, form.password),
    { onSuccess: () => navigate('/', { replace: true }) },
  );

  if (isAuthenticated) return <Navigate to="/" replace />;

  return (
    <AuthLayout
      title="Sign in"
      description="Access your calling workspace."
      footer={
        <>
          New here?{' '}
          <Link to="/register" className="font-medium text-primary hover:underline">
            Create an organisation
          </Link>
        </>
      }
    >
      <form
        className="space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          mutate().catch(() => {});
        }}
      >
        <ErrorState error={error} />

        <Field label="Email" required>
          <Input
            type="email"
            autoComplete="email"
            required
            value={form.email}
            onChange={(event) => setForm({ ...form, email: event.target.value })}
          />
        </Field>

        <Field label="Password" required>
          <Input
            type="password"
            autoComplete="current-password"
            required
            value={form.password}
            onChange={(event) => setForm({ ...form, password: event.target.value })}
          />
        </Field>

        <div className="flex justify-end">
          <Link to="/forgot-password" className="text-xs text-muted-foreground hover:text-foreground">
            Forgot your password?
          </Link>
        </div>

        <Button type="submit" className="w-full" isPending={isPending}>
          Sign in
        </Button>
      </form>
    </AuthLayout>
  );
}

export function RegisterPage() {
  const { register, isAuthenticated } = useAuth();
  const navigate = useNavigate();
  const [form, setForm] = useState({
    organisation_name: '',
    full_name: '',
    email: '',
    password: '',
  });

  const { mutate, isPending, error } = useMutation(() => register(form), {
    onSuccess: () => navigate('/', { replace: true }),
  });
  const fieldErrors = error?.fieldErrors || {};

  if (isAuthenticated) return <Navigate to="/" replace />;

  return (
    <AuthLayout
      title="Create your organisation"
      description="You will be its first administrator."
      footer={
        <>
          Already have an account?{' '}
          <Link to="/login" className="font-medium text-primary hover:underline">
            Sign in
          </Link>
        </>
      }
    >
      <form
        className="space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          mutate().catch(() => {});
        }}
      >
        {!error?.isValidation && <ErrorState error={error} />}

        <Field label="Organisation name" error={fieldErrors.organisation_name}>
          <Input
            value={form.organisation_name}
            placeholder="Acme Solar"
            onChange={(event) => setForm({ ...form, organisation_name: event.target.value })}
          />
        </Field>

        <Field label="Your name" error={fieldErrors.full_name}>
          <Input
            autoComplete="name"
            value={form.full_name}
            onChange={(event) => setForm({ ...form, full_name: event.target.value })}
          />
        </Field>

        <Field label="Email" required error={fieldErrors.email}>
          <Input
            type="email"
            autoComplete="email"
            required
            value={form.email}
            onChange={(event) => setForm({ ...form, email: event.target.value })}
          />
        </Field>

        <Field
          label="Password"
          required
          error={fieldErrors.password || (error?.isValidation ? error.message : undefined)}
          hint="At least 10 characters, combining three of: lowercase, uppercase, digits, symbols."
        >
          <Input
            type="password"
            autoComplete="new-password"
            required
            value={form.password}
            onChange={(event) => setForm({ ...form, password: event.target.value })}
          />
        </Field>

        <Button type="submit" className="w-full" isPending={isPending}>
          Create organisation
        </Button>
      </form>
    </AuthLayout>
  );
}

export function ForgotPasswordPage() {
  const [email, setEmail] = useState('');
  const [sent, setSent] = useState(false);

  const { mutate, isPending, error } = useMutation(() => authApi.forgotPassword(email), {
    onSuccess: () => setSent(true),
  });

  return (
    <AuthLayout
      title="Reset your password"
      description="We will email you a link to choose a new one."
      footer={
        <Link to="/login" className="font-medium text-primary hover:underline">
          Back to sign in
        </Link>
      }
    >
      {sent ? (
        // The same message regardless of whether the address has an account —
        // the API is deliberately silent on that, and so is this screen.
        <p className="text-sm text-muted-foreground">
          If that email address has an account, a reset link is on its way. The link
          is valid for one hour.
        </p>
      ) : (
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            mutate().catch(() => {});
          }}
        >
          <ErrorState error={error} />
          <Field label="Email" required>
            <Input
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </Field>
          <Button type="submit" className="w-full" isPending={isPending}>
            Send reset link
          </Button>
        </form>
      )}
    </AuthLayout>
  );
}

export function ResetPasswordPage() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const token = searchParams.get('token') || '';
  const [password, setPassword] = useState('');

  const { mutate, isPending, error } = useMutation(
    () => authApi.resetPassword(token, password),
    { onSuccess: () => navigate('/login', { replace: true }) },
  );

  return (
    <AuthLayout title="Choose a new password" description="Then sign in with it.">
      {!token ? (
        <p className="text-sm text-muted-foreground">
          This link is missing its reset token.{' '}
          <Link to="/forgot-password" className="font-medium text-primary hover:underline">
            Request a new one
          </Link>
          .
        </p>
      ) : (
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            mutate().catch(() => {});
          }}
        >
          <ErrorState error={error} />
          <Field
            label="New password"
            required
            hint="At least 10 characters, combining three of: lowercase, uppercase, digits, symbols."
          >
            <Input
              type="password"
              autoComplete="new-password"
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </Field>
          <Button type="submit" className="w-full" isPending={isPending}>
            Set new password
          </Button>
        </form>
      )}
    </AuthLayout>
  );
}
