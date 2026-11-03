import React, { useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import {
  BarChart3,
  CreditCard,
  Hash,
  Inbox,
  KeyRound,
  LayoutDashboard,
  LogOut,
  Menu,
  Moon,
  PhoneCall,
  PhoneOutgoing,
  Radio,
  ShieldBan,
  Sun,
  Users,
  UsersRound,
  Settings as SettingsIcon,
  X,
  Zap, Workflow } from 'lucide-react';
import { useAuth } from '../../auth/AuthProvider';
import { useTheme } from '../../context/ThemeContext';
import { isModuleEnabled, placeCallLabel } from '../../lib/productSurface';
import { cn } from '../../lib/utils';
import { ROLE_LABELS, initials, labelFor } from '../../lib/format';
import { Button } from '../ui';

/**
 * Application frame.
 *
 * Navigation is a list of real routes, so every screen is linkable, the browser
 * back button works and a refresh keeps you where you were. The previous shell
 * held the current screen in `useState` and switched on it, which meant one URL
 * for the whole application.
 *
 * Items are filtered by role: an agent is not shown a link that would return
 * 403 if they followed it.
 */

const NAV_SECTIONS = [
  {
    label: 'Calling',
    items: [
      { to: '/', label: 'Dashboard', icon: LayoutDashboard, end: true },
      { to: '/campaigns', label: 'Campaigns', icon: PhoneCall },
      { to: '/processes', label: 'Call processes', icon: Workflow },
      { to: '/calls', label: 'Call history', icon: BarChart3 },
      { to: '/dialer', label: placeCallLabel(), icon: PhoneOutgoing },
    ],
  },
  {
    label: 'Contacts',
    items: [
      { to: '/contacts', label: 'Contacts', icon: Users },
      { to: '/suppressions', label: 'Do-not-call list', icon: ShieldBan },
      { to: '/inbox', label: 'Shared inbox', icon: Inbox, module: 'inbox' },
    ],
  },
  {
    label: 'Operations',
    items: [
      { to: '/supervision', label: 'Live calls', icon: Radio, role: 'supervisor', module: 'supervision' },
      { to: '/numbers', label: 'Phone numbers', icon: Hash },
    ],
  },
  {
    label: 'Organisation',
    items: [
      { to: '/billing', label: 'Billing', icon: CreditCard, module: 'billing' },
      { to: '/team', label: 'Team', icon: UsersRound, role: 'admin', module: 'team' },
      { to: '/rules', label: 'Rules', icon: Zap, role: 'supervisor', module: 'automations' },
      { to: '/api-keys', label: 'API keys', icon: KeyRound, module: 'api_keys' },
      { to: '/settings', label: 'Settings', icon: SettingsIcon },
    ],
  },
];

export default function AppShell({ children }) {
  const { user, logout, hasRole } = useAuth();
  const { isDark, toggleTheme } = useTheme();
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const location = useLocation();

  // Close the drawer when navigating, or it stays over the page just arrived at.
  React.useEffect(() => setMobileNavOpen(false), [location.pathname]);

  const sections = NAV_SECTIONS.map((section) => ({
    ...section,
    items: section.items.filter(
      (item) => (!item.module || isModuleEnabled(item.module)) && (!item.role || hasRole(item.role)),
    ),
  })).filter((section) => section.items.length > 0);

  return (
    <div className="flex min-h-screen min-w-0 bg-background text-foreground">
      <Sidebar sections={sections} open={mobileNavOpen} onClose={() => setMobileNavOpen(false)} />

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-14 items-center justify-between gap-2 border-b border-border bg-background/80 px-3 backdrop-blur sm:h-16 sm:gap-4 sm:px-4 lg:px-8">
          <Button
            variant="ghost"
            size="sm"
            className="lg:hidden"
            onClick={() => setMobileNavOpen(true)}
            aria-label="Open navigation"
          >
            <Menu className="h-5 w-5" aria-hidden />
          </Button>

          <div className="ml-auto flex items-center gap-3">
            <Button
              variant="ghost"
              size="sm"
              onClick={toggleTheme}
              aria-label={isDark ? 'Switch to light theme' : 'Switch to dark theme'}
            >
              {isDark ? <Sun className="h-4 w-4" aria-hidden /> : <Moon className="h-4 w-4" aria-hidden />}
            </Button>

            <div className="flex items-center gap-3 border-l border-border pl-3">
              <div className="flex h-9 w-9 items-center justify-center rounded-full bg-primary/10 text-sm font-semibold text-primary">
                {initials(user?.full_name || user?.email)}
              </div>
              <div className="hidden text-right sm:block">
                <p className="max-w-[180px] truncate text-sm font-medium">
                  {user?.full_name || user?.email}
                </p>
                <p className="text-xs text-muted-foreground">
                  {labelFor(ROLE_LABELS, user?.role)}
                </p>
              </div>
              <Button variant="ghost" size="sm" onClick={logout} aria-label="Sign out">
                <LogOut className="h-4 w-4" aria-hidden />
              </Button>
            </div>
          </div>
        </header>

        <main className="min-w-0 flex-1 overflow-x-clip px-3 py-5 sm:px-4 sm:py-6 lg:px-8">
          <div className="mx-auto w-full max-w-7xl space-y-6">{children}</div>
        </main>
      </div>
    </div>
  );
}

function Sidebar({ sections, open, onClose }) {
  return (
    <>
      {open && (
        <div
          className="fixed inset-0 z-40 bg-background/80 backdrop-blur-sm lg:hidden"
          onClick={onClose}
          aria-hidden
        />
      )}
      <aside
        className={cn(
          // Phone: an overlay drawer, slid in and out.
          'fixed inset-y-0 left-0 z-50 flex w-64 shrink-0 flex-col border-r border-border bg-card',
          'transition-transform',
          open ? 'translate-x-0' : '-translate-x-full',
          // Desktop: pinned to the viewport while the page scrolls past it.
          //
          // `self-start` matters as much as `sticky` here: this is a flex row,
          // and the default `align-items: stretch` would make the sidebar as
          // tall as the whole page, leaving it nothing to stick within. Pairing
          // `h-screen` with `self-start` keeps it exactly one viewport tall, so
          // `top-0` has somewhere to hold it.
          'lg:sticky lg:top-0 lg:h-screen lg:self-start lg:translate-x-0',
        )}
      >
        <div className="flex h-16 items-center justify-between border-b border-border px-5">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-primary">
              <PhoneOutgoing className="h-4 w-4 text-primary-foreground" aria-hidden />
            </div>
            <span className="text-sm font-semibold tracking-tight">Outcalling</span>
          </div>
          <Button variant="ghost" size="sm" className="lg:hidden" onClick={onClose} aria-label="Close navigation">
            <X className="h-4 w-4" aria-hidden />
          </Button>
        </div>

        <nav className="flex-1 space-y-6 overflow-y-auto px-3 py-5">
          {sections.map((section) => (
            <div key={section.label}>
              <p className="px-3 pb-2 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                {section.label}
              </p>
              <ul className="space-y-0.5">
                {section.items.map((item) => (
                  <li key={item.to}>
                    <NavLink
                      to={item.to}
                      end={item.end}
                      className={({ isActive }) =>
                        cn(
                          'flex items-center gap-3 rounded-xl px-3 py-2 text-sm transition-colors',
                          isActive
                            ? 'bg-primary/10 font-medium text-primary'
                            : 'text-muted-foreground hover:bg-accent hover:text-foreground',
                        )
                      }
                    >
                      <item.icon className="h-4 w-4 shrink-0" aria-hidden />
                      {item.label}
                    </NavLink>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </nav>
      </aside>
    </>
  );
}
