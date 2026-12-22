import { useEffect, useRef, useState } from 'react';
import { locale, t } from '../../i18n';

/** A 3D piece turning in the hand: STL, OBJ, 3MF, GLB. Loaded on demand (three.js, MIT). */
export default function Piece({ url, path }: { url: string; path: string }) {
  const host = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    let gone = false;
    let cleanup = () => undefined as void;
    setError('');
    setSize('');
    void (async () => {
      const THREE = await import('three');
      const { OrbitControls } = await import('three/examples/jsm/controls/OrbitControls.js');
      const answer = await fetch(url, { credentials: 'same-origin' });
      if (!answer.ok) throw new Error(t('Could not read the file.'));
      const buffer = await answer.arrayBuffer();
      const el = host.current;
      if (gone || !el) return;
      const ext = (/\.([a-z0-9]+)$/i.exec(path)?.[1] ?? '').toLowerCase();
      const style = getComputedStyle(el);
      const tone = (name: string, other: string) => { try { return new THREE.Color(style.getPropertyValue(name).trim() || other); } catch { return new THREE.Color(other); } };
      const plain = new THREE.MeshStandardMaterial({ color: tone('--fs-text-3', 'gray'), roughness: .72, metalness: .04 });
      let root: import('three').Object3D;
      if (ext === 'stl') {
        const { STLLoader } = await import('three/examples/jsm/loaders/STLLoader.js');
        const geometry = new STLLoader().parse(buffer);
        geometry.computeVertexNormals();
        root = new THREE.Mesh(geometry, plain);
      } else if (ext === 'obj') {
        const { OBJLoader } = await import('three/examples/jsm/loaders/OBJLoader.js');
        root = new OBJLoader().parse(new TextDecoder().decode(buffer));
        root.traverse((o) => { const mesh = o as import('three').Mesh; if (mesh.isMesh) mesh.material = plain; });
      } else if (ext === '3mf') {
        const { ThreeMFLoader } = await import('three/examples/jsm/loaders/3MFLoader.js');
        root = new ThreeMFLoader().parse(buffer);
      } else {
        const { GLTFLoader } = await import('three/examples/jsm/loaders/GLTFLoader.js');
        root = (await new Promise<{ scene: import('three').Object3D }>((ok, bad) => new GLTFLoader().parse(buffer, '', ok, bad))).scene;
      }
      if (gone) return;
      // Pieces for printing stand on Z; the scene stands on Y.
      if (ext === 'stl' || ext === '3mf') root.rotation.x = -Math.PI / 2;
      root.updateMatrixWorld(true);
      const box = new THREE.Box3().setFromObject(root);
      const span = box.getSize(new THREE.Vector3());
      const middle = box.getCenter(new THREE.Vector3());
      const reach = Math.max(span.x, span.y, span.z, 1e-3);
      const scene = new THREE.Scene();
      scene.add(root, new THREE.HemisphereLight(tone('--fs-text-1', 'white'), tone('--fs-canvas', 'black'), 1.5));
      const key = new THREE.DirectionalLight(tone('--fs-text-1', 'white'), 2.1);
      key.position.set(middle.x + reach, middle.y + reach * 1.6, middle.z + reach * .9);
      scene.add(key);
      const grid = new THREE.GridHelper(reach * 2.4, 24, tone('--fs-text-off', 'gray'), tone('--fs-text-off', 'gray'));
      grid.material.transparent = true;
      grid.material.opacity = .22;
      grid.position.set(middle.x, box.min.y, middle.z);
      scene.add(grid);
      const camera = new THREE.PerspectiveCamera(34, 1, reach / 200, reach * 60);
      camera.position.copy(middle).add(new THREE.Vector3(1, .72, 1.25).normalize().multiplyScalar(reach * 2.5));
      const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
      el.appendChild(renderer.domElement);
      const controls = new OrbitControls(camera, renderer.domElement);
      controls.target.copy(middle);
      const draw = () => renderer.render(scene, camera);
      const fit = () => {
        const w = el.clientWidth || 1;
        const h = el.clientHeight || 1;
        renderer.setSize(w, h);
        camera.aspect = w / h;
        camera.updateProjectionMatrix();
        draw();
      };
      controls.addEventListener('change', draw);
      controls.update();
      const watch = new ResizeObserver(fit);
      watch.observe(el);
      fit();
      const figure = (n: number) => n.toLocaleString(locale(), { maximumFractionDigits: n < 10 ? 2 : 1 });
      setSize([span.x, ext === 'stl' || ext === '3mf' ? span.z : span.y, ext === 'stl' || ext === '3mf' ? span.y : span.z].map(figure).join(' × '));
      cleanup = () => { watch.disconnect(); controls.dispose(); renderer.dispose(); renderer.domElement.remove(); };
    })().catch((e: Error) => { if (!gone) setError(e.message); });
    return () => { gone = true; cleanup(); };
  }, [url, path]);

  return (
    <div className="fs-beside__piece" data-testid="piece-view" data-ready={size ? 'true' : undefined}>
      <div ref={host} />
      {error ? <p role="alert">{error}</p> : size && <p>{size}</p>}
    </div>
  );
}
