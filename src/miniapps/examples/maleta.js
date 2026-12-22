const BLOQUES = ['Ropa', 'Aseo', 'Aparatos', 'Papeles'];
const CUANTO = [{ value: 'una', label: 'Una' }, { value: 'dia', label: 'Una por día' }, { value: 'dos', label: 'Una cada dos días' }, { value: 'tres', label: 'Una cada tres días' }];
const CADA = { dia: 1, dos: 2, tres: 3 };
const SIEMPRE = [
  ['Camisetas', 'Ropa', 'dia'], ['Calcetines', 'Ropa', 'dia'], ['Ropa interior', 'Ropa', 'dia'], ['Pantalones', 'Ropa', 'tres'], ['Pijama', 'Ropa', 'una'], ['Abrigo', 'Ropa', 'una'],
  ['Cepillo de dientes', 'Aseo', 'una'], ['Desodorante', 'Aseo', 'una'], ['Medicinas', 'Aseo', 'una'],
  ['Cargador del móvil', 'Aparatos', 'una'], ['Auriculares', 'Aparatos', 'una'],
  ['DNI', 'Papeles', 'una'], ['Tarjetas', 'Papeles', 'una'], ['Billetes', 'Papeles', 'una'],
].map(([nombre, bloque, cuanto], pos) => ({ nombre, bloque, cuanto, pos }));

function Maleta() {
  const cosas = useList('cosas', { order: 'manual', seed: SIEMPRE });
  const [viaje, setViaje] = useValue('viaje', { nombre: '', dias: 3 });
  const dentro = cosas.filter(c => c.dentro);
  const cantidad = c => CADA[c.cuanto] ? Math.max(1, Math.ceil(viaje.dias / CADA[c.cuanto])) : 1;
  const campos = [
    { name: 'nombre', label: 'Qué', required: true, placeholder: 'Bañador' },
    { name: 'bloque', label: 'Bloque', type: 'choice', options: BLOQUES, default: BLOQUES[0], required: true },
    { name: 'cuanto', label: 'Cuántas', type: 'choice', options: CUANTO, default: 'una', required: true }];
  const editar = async c => { const r = await askFor(c.nombre, campos, { value: c }); if (r) cosas.update(c, r); };
  const otro = async () => {
    const r = await askFor('Otro viaje', [{ name: 'nombre', label: 'Dónde', placeholder: 'Lisboa' }, { name: 'dias', label: 'Días', type: 'number', min: 1, required: true, default: 3 }], { yes: 'Empezar' });
    if (r) { dentro.forEach(c => cosas.update(c, { dentro: false })); setViaje({ nombre: r.nombre || '', dias: r.dias }); }
  };

  return html`
    <App title=${viaje.nombre || 'Maleta'} summary=${cosas.length && dentro.length === cosas.length ? 'Maleta hecha' : `Faltan ${cosas.length - dentro.length} de ${cosas.length}`}
      actions=${html`<Button small icon="plane" onClick=${otro}>Otro viaje</Button>`}>
      <Meter label="Dentro" value=${dentro.length} max=${cosas.length || 1} active />
      <Row><Stepper label="Días" min=${1} max=${90} value=${viaje.dias} onChange=${dias => setViaje(v => ({ ...v, dias }))} /></Row>
      ${BLOQUES.map(b => {
        const suyas = cosas.filter(c => c.bloque === b);
        const faltan = suyas.filter(c => !c.dentro).length;
        return suyas.length > 0 && html`
          <Section key=${b} title=${b} detail=${faltan ? `faltan ${faltan}` : 'hecho'} fold>
            <List of=${suyas} item=${c => html`<Item title=${c.nombre} done=${c.dentro} onCheck=${v => cosas.update(c, { dentro: v })} after=${cantidad(c) > 1 ? cantidad(c) : ''} onEdit=${() => editar(c)} onRemove=${() => cosas.remove(c)} />`} />
          </Section>`;
      })}
      <Section title="Añadir"><Form fields=${campos} save="Añadir" onSave=${c => cosas.add(c)} /></Section>
    </App>`;
}
run(Maleta);
