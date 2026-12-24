function Bobinas() {
  const bobinas = useList('bobinas');
  const gastos = useList('gastos', { order: 'newest' });
  const quedan = b => Math.max(0, (b.gramos || 0) - sum(gastos.filter(g => g.bobina === b.id), 'gramos'));
  const filas = bobinas.map(b => ({ ...b, quedan: quedan(b) }));
  const pocas = filas.filter(f => f.quedan < 150 && !f.gastada);
  const vivas = filas.filter(f => !f.gastada);
  const campos = [{ name: 'nombre', label: 'Colour', required: true, placeholder: 'Matt black' }, { name: 'material', label: 'Material', type: 'choice', options: ['PLA', 'PETG', 'ABS', 'TPU', { value: 'Resina', label: 'Resin' }], default: 'PLA' }, { name: 'gramos', label: 'Grams', type: 'number', required: true, default: 1000, min: 1 }, { name: 'color', label: 'Swatch', type: 'color' }];
  const gastar = async b => { const r = await askFor(`Use from ${b.nombre}`, [{ name: 'pieza', label: 'Part' }, { name: 'gramos', label: 'Grams', type: 'number', required: true, min: 1, check: v => v > quedan(b) ? `${num(quedan(b))} g left` : '' }]); if (r) gastos.add({ ...r, bobina: b.id }); };
  const nueva = async () => { const r = await askFor('New spool', campos); if (r) bobinas.add(r); };
  return html`
    <App title="Spools" summary=${pocas.length ? `${pocas.map(p => p.nombre).join(', ')}: running low` : `${num(sum(vivas, 'quedan') / 1000, 1)} kg on ${plural(vivas.length, 'spool', 'spools')}`} actions=${html`<Button small icon="plus" onClick=${nueva}>Spool</Button>`}>
      ${bobinas.length ? html`<Stack>
        ${sortBy(vivas, 'quedan').map(b => html`<div key=${b.id}><Meter label=${`${b.nombre}, ${b.material === 'Resina' ? 'Resin' : b.material}`} value=${b.quedan} max=${b.gramos} detail=${`${num(b.quedan)} g`} active=${b.quedan < 150} />
          <Row><Button small icon="minus" onClick=${() => gastar(b)}>Use</Button><Button small quiet onClick=${async () => { const r = await askFor(b.nombre, campos, { value: b }); if (r) bobinas.update(b.id, r); }}>Edit</Button><Button small quiet onClick=${() => bobinas.update(b.id, { gastada: true })}>Finished</Button></Row></div>`)}
      </Stack>` : html`<Empty title="No spools" action=${html`<Button main icon="plus" onClick=${nueva}>Add the first</Button>`} />`}
      <Section title="Used" count=${gastos.length}>
        <List of=${gastos} limit=${15} empty="What you use shows here" item=${g => html`<Item title=${g.pieza || 'No name'} detail=${`${bobinas.get(g.bobina)?.nombre || 'Removed spool'}, ${when(g.at)}`} after=${`${num(g.gramos)} g`} onRemove=${() => gastos.remove(g)} />`} />
      </Section>
    </App>`;
}
run(Bobinas);
