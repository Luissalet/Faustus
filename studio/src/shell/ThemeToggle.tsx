import { Contrast } from 'lucide-react';
import { IconButton } from '../components';
import { t } from '../i18n';
import { useAppearance } from './appearance';
import { resolvedTheme, setTheme, useTheme } from './theme';

/** Dark or light, one press. A palette of the person's own decides by itself, so there it is not drawn. */
export function ThemeToggle() {
  useTheme();
  const { theme } = useAppearance();
  if (theme.name !== 'studio' && theme.colors) return null;
  const dark = resolvedTheme() === 'dark';
  return <IconButton icon={Contrast} size="sm" label={dark ? t('Light theme') : t('Dark theme')} onClick={() => setTheme(dark ? 'light' : 'dark')} testId="theme-toggle" />;
}
