import { Button, ListRow, host } from '@hermes/plugin-sdk'
import { jsx } from 'react/jsx-runtime'

const API_KEYS_PATH = '/settings?tab=keys&key=MISTRAL_API_KEY'

export default {
  id: 'hermes-vibe',
  name: 'Mistral Vibe',
  defaultEnabled: true,
  register(ctx) {
    ctx.registerSettingsPage?.({
      id: 'settings',
      title: 'hermes-vibe',
      icon: 'key',
      render: function Settings() {
        return jsx(ListRow, {
          title: 'Mistral API key',
          description:
            'API keys are managed in Settings → API keys. Open that page to change MISTRAL_API_KEY and all other API keys Hermes uses.',
          action: jsx(Button, {
            onClick: () => host.navigate(API_KEYS_PATH),
            children: 'Open API keys'
          })
        })
      }
    })
  }
}
