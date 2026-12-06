import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { App, TitleBar } from './App'
import { ErrorBoundary, ScreenProblem } from './ErrorBoundary'
import '@fontsource/chakra-petch/500.css'
import '@fontsource/chakra-petch/600.css'
import '@fontsource/chakra-petch/700.css'
import '@fontsource/barlow/400.css'
import '@fontsource/barlow/500.css'
import '@fontsource/barlow/600.css'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/600.css'
import './styles.css'
import './editor/editor.css' // after the board's styles, so the editor's own versions of shared classes win

// Last line of defence: if the frame itself fails, the window still gets a title bar (drag, minimise, close) and a Reload button.
createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary
      fallback={(e) => (
        <>
          <TitleBar title="Shorts Pipeline" />
          <ScreenProblem error={e} />
        </>
      )}
    >
      <App />
    </ErrorBoundary>
  </StrictMode>
)
