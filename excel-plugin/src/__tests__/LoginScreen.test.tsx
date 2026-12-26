import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import LoginScreen from '../components/LoginScreen/LoginScreen';
import { ThemeProvider } from '@mui/material';
import { theme } from '../theme';

function renderLogin(props: Partial<Parameters<typeof LoginScreen>[0]> = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <LoginScreen
        profile={props.profile}
        onLogin={props.onLogin || vi.fn()}
        loading={props.loading || false}
        error={props.error || null}
      />
    </ThemeProvider>,
  );
}

describe('LoginScreen', () => {
  it('renders server URL, tenant, email, and password fields', async () => {
    renderLogin();
    await waitFor(() => {
      expect(screen.getByLabelText('Server URL')).toBeDefined();
      expect(screen.getByLabelText('Tenant')).toBeDefined();
      expect(screen.getByLabelText('Email')).toBeDefined();
      expect(screen.getByLabelText('Password')).toBeDefined();
    });
  });

  it('calls onLogin with form values on submit', async () => {
    const onLogin = vi.fn();
    renderLogin({ onLogin });
    await waitFor(() => {
      expect(screen.getByLabelText('Server URL')).toBeDefined();
    });
    fireEvent.change(screen.getByLabelText('Server URL'), { target: { value: 'https://test.com' } });
    fireEvent.change(screen.getByLabelText('Tenant'), { target: { value: 'test-tenant' } });
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'user@test.com' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'secret' } });
    fireEvent.submit(screen.getByLabelText('Server URL').closest('form')!);
    await waitFor(() => {
      expect(onLogin).toHaveBeenCalledWith(
        { serverUrl: 'https://test.com', tenantId: 'test-tenant', email: 'user@test.com', password: 'secret' },
        false,
      );
    });
  });

  it('submits the selected connection even when the pane has a default origin', async () => {
    const onLogin = vi.fn();
    const profile = {
      id: 'saved', name: 'Reporting', serverUrl: 'https://reports.example',
      tenantId: 'reports', email: 'user@example.com', createdAt: '',
    };
    renderLogin({ profile, onLogin });
    const password = screen.getByLabelText('Password') as HTMLInputElement;
    expect(password.value).toBe('');
    fireEvent.change(password, { target: { value: 'entered' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    expect(onLogin).toHaveBeenCalledWith({
      serverUrl: profile.serverUrl, tenantId: profile.tenantId, email: profile.email, password: 'entered',
    }, false);
    await waitFor(() => expect(password.value).toBe(''));
  });

  it('shows error alert when error prop is set', async () => {
    renderLogin({ error: 'Invalid credentials' });
    await waitFor(() => {
      expect(screen.getByText('Invalid credentials')).toBeDefined();
    });
  });

  it('submit button shows CircularProgress when loading', async () => {
    renderLogin({ loading: true });
    await waitFor(() => {
      expect(screen.queryByText('Sign In')).toBeNull();
      const btns = screen.getAllByRole('button');
      const submitBtn = btns.find(b => b.getAttribute('type') === 'submit');
      expect(submitBtn).toBeDefined();
      expect(submitBtn!.hasAttribute('disabled')).toBe(true);
    });
  });

  it('submit button is disabled when form is incomplete', async () => {
    renderLogin();
    await waitFor(() => {
      const btns = screen.getAllByRole('button');
      const submitBtn = btns.find(b => b.getAttribute('type') === 'submit');
      expect(submitBtn).toBeDefined();
      expect(submitBtn!.hasAttribute('disabled')).toBe(true);
    });
  });
});
