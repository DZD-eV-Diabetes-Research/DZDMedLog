// Store to handle the User-information

import { defineStore } from '#imports'
import type {SchemaUser} from '#open-fetch-schemas/medlogapi'

interface UserStore {
    currentUserId?: string
    users: SchemaUser[]
}

export const useUserStore = defineStore('UserStore', {
    state: (): UserStore => ({
        currentUserId: undefined,
        users: [],
    }),
    actions: {
        async setActive(userId: string, active: boolean): Promise<void> {
            const updatedUser = await usePutUserDeactivated(userId, !active);
            this.upsertUser(updatedUser);
        },
        async setUserInfo() {
            const me = await useGetUserMe();
            this.upsertUser(me);
            this.currentUserId = me.id;
            // What the user may do belongs to who they are: load both together, so the menu
            // is right directly after a login without reloading the page.
            await useStudyPermissionStore().loadAccessOfCurrentUser();
        },
        async loadUsers(includeDeactivated = true) {
            const users = await useGetUsers(includeDeactivated);
            for (const user of users) {
                this.upsertUser(user);
            }
        },
        upsertUser(userToUpsert: SchemaUser) {
            const indexOfExistingUser = this.users.findIndex(user => user.id === userToUpsert.id);
            if (indexOfExistingUser !== -1) {
                this.users[indexOfExistingUser] = userToUpsert;
            } else {
                this.users.push(userToUpsert);
            }
        },
    },
    getters: {
        allUsers: (state): SchemaUser[] => {
            return state.users
        },
        currentUser: (state): SchemaUser | null => {
            const foundUser = state.users.find(user => user.id === state.currentUserId);
            return foundUser ? foundUser : null;
        },
        isLoggedIn(): boolean{
            return this.currentUser !== null
        },
        nameForUser(state: UserStore) {
            return (userId: string) => {
                const user = state.users.find(item => item.id === userId);

                return user ? (user.display_name ?? user.user_name) : undefined;
            };
        }
    },
}) 
