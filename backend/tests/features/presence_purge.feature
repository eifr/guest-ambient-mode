Feature: Presence grace period and guaranteed wipe
  A guest's phone may sleep on Wi-Fi; only a real departure past the grace period wipes their photos.

  Scenario: Brief Wi-Fi sleep does not drop the guest
    Given a guest is sharing a photo with the TV
    When the guest's phone is absent from the LAN for 120 seconds
    Then the guest is still sharing the photo

  Scenario: Guest reappearing within the grace period resets the timer
    Given a guest is sharing a photo with the TV
    When the guest's phone is absent from the LAN for 120 seconds
    And the guest's phone reappears on the LAN
    And the guest's phone is absent from the LAN for 100 seconds
    Then the guest is still sharing the photo

  Scenario: Disconnect past the grace period wipes everything
    Given a guest is sharing a photo with the TV
    And the TV has streamed and cached that photo
    When the guest's phone is absent from the LAN for more than 180 seconds
    Then the guest session is purged from memory
    And the image cache holds nothing for the guest
    And the remote Picker session is deleted
    And the TV receives a guest_removed event

  Scenario: Stop sharing wipes immediately
    Given a guest is sharing a photo with the TV
    When the guest taps stop sharing and leave now
    Then the guest session is purged from memory
    And the remote Picker session is deleted
    And the TV receives a guest_removed event
