import { useEffect, useRef, useState, type ReactElement } from 'react'

/** A picture of a footage frame from the engine. One that fails to load (the engine was busy making that very frame
 *  for another request, or tidying its folder) is asked for once more a moment later, instead of staying a broken
 *  picture until the editor is opened again. */
export function Thumb({ src, alt = '', lazy = false }: { src: string; alt?: string; lazy?: boolean }): ReactElement {
  const [again, setAgain] = useState(0)
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useEffect(() => {
    setAgain(0)
    return () => clearTimeout(timer.current)
  }, [src])
  return (
    <img
      src={again ? `${src}&again=${again}` : src}
      alt={alt}
      loading={lazy ? 'lazy' : undefined}
      draggable={false}
      onError={() => {
        if (again === 0) timer.current = setTimeout(() => setAgain(1), 500)
      }}
    />
  )
}
