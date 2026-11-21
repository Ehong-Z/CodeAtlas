import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { CSSProperties, KeyboardEvent } from 'react';

interface Option {
  value: string;
  label: string;
  description?: string;
}

interface Props {
  id: string;
  value: string;
  options: readonly Option[];
  disabled?: boolean;
  describedBy?: string;
  onChange: (value: string) => void;
}

export default function SelectMenu({ id, value, options, disabled = false, describedBy, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [position, setPosition] = useState<CSSProperties>();
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef({ text: '', time: 0 });
  const selected = Math.max(0, options.findIndex(option => option.value === value));
  const expanded = open && !disabled;
  const listId = `${id}-options`;

  useLayoutEffect(() => {
    if (disabled) setOpen(false);
    if (!expanded || !triggerRef.current || !menuRef.current) return;
    const anchor = triggerRef.current.getBoundingClientRect();
    const dialog = triggerRef.current.closest('dialog')?.getBoundingClientRect();
    const topEdge = Math.max(8, (dialog?.top ?? 0) + 8);
    const bottomEdge = Math.min(window.innerHeight - 8, (dialog?.bottom ?? window.innerHeight) - 8);
    const below = Math.max(0, bottomEdge - anchor.bottom - 6);
    const above = Math.max(0, anchor.top - topEdge - 6);
    const menu = menuRef.current;
    const frame = menu.parentElement;
    const desired = Math.min(384, menu.scrollHeight + (frame ? frame.offsetHeight - frame.clientHeight : 0));
    const upwards = below < desired && above > below;
    const height = Math.min(desired, upwards ? above : below);
    setPosition({ left: anchor.left, top: upwards ? anchor.top - height - 6 : anchor.bottom + 6, width: anchor.width, maxHeight: height });
  }, [expanded, disabled, options]);

  useLayoutEffect(() => {
    const menu = menuRef.current;
    const option = menu?.children[active] as HTMLElement | undefined;
    if (!expanded || !menu || !option) return;
    if (option.offsetTop < menu.scrollTop) menu.scrollTop = option.offsetTop;
    else if (option.offsetTop + option.offsetHeight > menu.scrollTop + menu.clientHeight) {
      menu.scrollTop = option.offsetTop + option.offsetHeight - menu.clientHeight;
    }
  }, [expanded, active, position]);

  useEffect(() => {
    if (!expanded) return;
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Node && !rootRef.current?.contains(event.target)) setOpen(false);
    };
    const moved = (event: Event) => {
      if (!(event.target instanceof Node) || !menuRef.current?.contains(event.target)) setOpen(false);
    };
    document.addEventListener('pointerdown', outside);
    window.addEventListener('resize', moved);
    window.addEventListener('scroll', moved, true);
    return () => {
      document.removeEventListener('pointerdown', outside);
      window.removeEventListener('resize', moved);
      window.removeEventListener('scroll', moved, true);
    };
  }, [expanded]);

  const choose = (index: number) => {
    if (disabled || !options[index]) return;
    if (options[index].value !== value) onChange(options[index].value);
    setOpen(false);
    triggerRef.current?.focus({ preventScroll: true });
  };

  const keyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;
    if (event.key === 'Escape' && expanded) {
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
    } else if (event.key === 'Tab') {
      setOpen(false);
    } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1
        : expanded ? (active + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length : selected;
      setActive(next);
      setOpen(true);
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      if (expanded) choose(active);
      else { setActive(selected); setOpen(true); }
    } else if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const now = Date.now();
      const text = (now - searchRef.current.time < 700 ? searchRef.current.text : '') + event.key.toLocaleLowerCase();
      searchRef.current = { text, time: now };
      const match = options.findIndex(option => option.label.toLocaleLowerCase().startsWith(text));
      if (match >= 0) { event.preventDefault(); setActive(match); setOpen(true); }
    }
  };

  return <div ref={rootRef} className="select-menu" onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false); }}>
    <button ref={triggerRef} id={id} type="button" className="select-menu-trigger" role="combobox" aria-labelledby={`${id}-label`} aria-describedby={describedBy} aria-haspopup="listbox" aria-expanded={expanded} aria-controls={listId} aria-activedescendant={expanded ? `${id}-option-${active}` : undefined} disabled={disabled} onKeyDown={keyDown} onClick={() => { setActive(selected); setOpen(current => !current); }}>
      <span className="select-menu-value">{options[selected]?.label}</span>
      <span className="select-menu-indicator" aria-hidden="true"><svg className="select-menu-chevron" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d="m8 10 4 4 4-4" /></svg></span>
    </button>
    {expanded && <div className="select-menu-options" style={position ?? { visibility: 'hidden' }}>
      <div ref={menuRef} id={listId} role="listbox" aria-labelledby={`${id}-label`} className="select-menu-scroll">
      {options.map((option, index) => <div key={option.value} id={`${id}-option-${index}`} role="option" aria-selected={option.value === value} className="select-menu-option" data-active={index === active} onPointerMove={event => { if (event.pointerType === 'mouse') setActive(index); }} onPointerDown={event => event.preventDefault()} onClick={() => choose(index)}>
        <span className="select-menu-option-copy"><span>{option.label}</span>{option.description && <small>{option.description}</small>}</span>
        <svg className="select-menu-check" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m5 12 4 4L19 6" /></svg>
      </div>)}
      </div>
    </div>}
  </div>;
}
